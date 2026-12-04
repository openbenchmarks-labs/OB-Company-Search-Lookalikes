"""Env loading and the one HTTP client every tool adapter uses.

Every call made inside `capture_http_calls()` is also recorded, with auth
headers redacted, so each run keeps a full audit trail of what was sent.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import threading
import time
import urllib.parse
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError

from .models import RawHttpCall

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
HTTP_TIMEOUT_SEC = 60
HTTP_ATTEMPTS = 3
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

_SESSIONS: dict[str, requests.Session] = {}
_SESSIONS_LOCK = threading.Lock()
_CONNECT = threading.local()


def connect_ms() -> float:
    """Milliseconds this thread has spent opening connections (DNS, TCP and TLS) so far. A timer subtracts the
    change over the call it times, so no latency includes our connection setup, whichever call opens one."""
    return getattr(_CONNECT, "ms", 0.0)


def _timed(connection_cls: type) -> type:
    class TimedConnection(connection_cls):
        def connect(self) -> None:
            started = time.perf_counter()
            try:
                super().connect()
            finally:
                _CONNECT.ms = connect_ms() + (time.perf_counter() - started) * 1000

    return TimedConnection


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _timed(HTTPConnection)


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _timed(HTTPSConnection)


class _TimedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}


def session_for(url: str) -> requests.Session:
    """The kept-open session for the URL's host, so calls reuse its connections."""
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(origin)
        if session is None:
            session = requests.Session()
            adapter = _TimedAdapter()
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            _SESSIONS[origin] = session
    return session


# Headers that carry secrets — normalized to lowercase for case-insensitive
# matching. Anything matched here is redacted before the raw artifact lands
# on disk so the open-sourced traces can't leak API credentials.
REDACTED_HEADER_NAMES = {
    "x-api-key",
    "x-api-token",
    "authorization",
    "x-auth-token",
    "x-token",
    "api-key",
    "api_key",
    "apikey",
    "x-discolike-key",
}
REDACTED_PLACEHOLDER = "***REDACTED***"


def load_dotenv(path: Path = ENV_FILE) -> None:
    """Minimal .env loader. Strips a leading `export ` so shell-style lines
    (`export FOO=bar`) work the same as plain `FOO=bar`."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def require_env(*keys: str) -> dict[str, str]:
    """Read each key from env; raise if any is missing. Returns the dict
    of {key: value}. Use at the top of a tool adapter so the failure
    mode is clear."""
    load_dotenv()
    missing = [k for k in keys if not os.environ.get(k)]
    if missing:
        raise RuntimeError(
            f"missing required env var(s): {', '.join(missing)} — set in .env"
        )
    return {k: os.environ[k] for k in keys}


# Active capture buffer for HTTP calls. Set by `capture_http_calls()`.
# When set, every successful and failed `http_request()` call appends a
# `RawHttpCall` to this list. Used by the runner to record the full
# audit trail per (seed, tool, config) attempt.
_HTTP_TRACE: ContextVar[list[RawHttpCall] | None] = ContextVar(
    "lookalike_http_trace", default=None
)


@contextlib.contextmanager
def capture_http_calls() -> Iterator[list[RawHttpCall]]:
    """Context manager that captures every `http_request()` call made
    inside the block. Returns the list buffer so the caller can drain it
    after the block exits.

    Usage in the runner:
        with capture_http_calls() as calls:
            result = runner["run"](seed, k, config)
        attempt["vendor_calls"] = [raw_http_call_to_dict(c) for c in calls]
    """
    buf: list[RawHttpCall] = []
    token = _HTTP_TRACE.set(buf)
    try:
        yield buf
    finally:
        _HTTP_TRACE.reset(token)


def record_vendor_call(
    *,
    method: str,
    url: str,
    request_body: Any,
    response_status: int,
    response_body: Any,
    elapsed_ms: int,
) -> None:
    """Add a non-HTTP vendor invocation (for example a local vendor CLI) to the
    same raw audit trail as HTTP-backed adapters.

    request_headers is empty by construction: a CLI carries its credentials in
    the environment or a config file, not in a header we could capture, so
    there is nothing to redact and nothing to claim we captured.
    """
    trace = _HTTP_TRACE.get()
    if trace is None:
        return
    trace.append(
        RawHttpCall(
            method=method,
            url=url,
            request_headers={},
            request_body=request_body,
            response_status=response_status,
            response_body=response_body,
            response_text_preview=json.dumps(response_body, ensure_ascii=False)[:4096],
            elapsed_ms=elapsed_ms,
        )
    )


def _redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """Replace values of well-known auth headers with REDACTED_PLACEHOLDER
    so the open-source raw artifacts can't leak API keys."""
    out: dict[str, str] = {}
    for k, v in headers.items():
        out[k] = REDACTED_PLACEHOLDER if k.lower() in REDACTED_HEADER_NAMES else v
    return out


def http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    body_encoding: str = "json",
    timeout: int = HTTP_TIMEOUT_SEC,
) -> tuple[int, Any, int]:
    """Returns (status, json_or_text, elapsed_ms). Raises the network error when the last allowed attempt fails.
    Each call goes over the host's kept-open session.

    A GET is retried on network errors and on 429, 500, 502, 503 and 504, with backoff; a numeric Retry-After sets
    the wait, an HTTP date does not. Any other method is resent only when its connection never opened (a connect
    timeout, refused connection or failed DNS lookup): a request the server may already have received is never sent
    twice.

    When a `capture_http_calls()` context is active, every attempt is also appended to the active trace buffer as a
    fully redacted `RawHttpCall`; a send that got no response is recorded with response_status 0. Adapters don't
    need to know — the capture is transparent."""
    data: bytes | None = None
    hdrs = dict(headers or {})
    if body is not None and method.upper() != "GET":
        if body_encoding == "form":
            data = urllib.parse.urlencode(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
    hdrs.setdefault("Accept", "application/json")
    # Several vendors (Ocean, Lusha) sit behind Cloudflare and return a 403
    # "Error 1010: Access denied" for a default Python client UA. A
    # mainstream desktop UA passes their bot filters reliably and is also
    # the right thing to do for any benchmark talking to public APIs.
    hdrs.setdefault(
        "User-Agent",
        "openbenchmarks-lookalikes/0.1 (+https://openbenchmarks.com/lookalikes)",
    )

    session = session_for(url)
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        start = time.monotonic()
        connect_before = connect_ms()
        try:
            response = session.request(method.upper(), url, data=data, headers=hdrs, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout) as exc:
            _record(method, url, hdrs, body, 0, {"error": f"{type(exc).__name__}: {exc}"}, "", start, connect_before)
            if attempt == HTTP_ATTEMPTS or not _may_resend(method, exc):
                raise
            time.sleep(2**attempt)
            continue
        response_text = response.content.decode("utf-8", errors="replace")
        parsed: Any
        try:
            parsed = json.loads(response_text)
        except json.JSONDecodeError:
            parsed = response_text
        status = response.status_code
        elapsed_ms = _record(method, url, hdrs, body, status, parsed, response_text, start, connect_before)
        if method.upper() == "GET" and status in RETRY_STATUSES and attempt < HTTP_ATTEMPTS:
            time.sleep(_retry_after_sec(response.headers.get("Retry-After")) or 2**attempt)
            continue
        return status, parsed, elapsed_ms
    raise AssertionError("unreachable")


def _may_resend(method: str, exc: requests.RequestException) -> bool:
    """A GET can always be sent again. Any other method only when no connection opened."""
    if method.upper() == "GET":
        return True
    cause = exc.args[0] if exc.args else None
    return isinstance(exc, requests.ConnectTimeout) or (
        isinstance(cause, MaxRetryError) and isinstance(cause.reason, ConnectTimeoutError)
    )


def _record(
    method: str,
    url: str,
    hdrs: dict[str, str],
    body: Any,
    status: int,
    parsed: Any,
    response_text: str,
    start: float,
    connect_before: float,
) -> int:
    """Appends one attempt to the active trace and returns its elapsed ms, without the connection setup in it."""
    elapsed_ms = int((time.monotonic() - start) * 1000 - (connect_ms() - connect_before))
    trace = _HTTP_TRACE.get()
    if trace is not None:
        trace.append(
            RawHttpCall(
                method=method.upper(),
                url=url,
                request_headers=_redact_headers(hdrs),
                request_body=body,  # already JSON-ish; safe to serialize
                response_status=status,
                response_body=parsed,
                response_text_preview=response_text[:4096],
                elapsed_ms=elapsed_ms,
            )
        )
    return elapsed_ms


def _retry_after_sec(value: str | None) -> float | None:
    try:
        seconds = float(value or "")
    except ValueError:
        return None
    return min(seconds, 60.0) if math.isfinite(seconds) and seconds > 0 else None
