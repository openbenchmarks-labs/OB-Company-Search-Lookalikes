"""Env loading and the one HTTP client every tool adapter uses.

Every call made inside `capture_http_calls()` is also recorded, with auth
headers redacted, so each run keeps a full audit trail of what was sent.
"""
from __future__ import annotations

import contextlib
import json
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

from .models import RawHttpCall

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
HTTP_TIMEOUT_SEC = 60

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


# Connection setup time per thread. Each call stays on the thread that makes it, so the delta
# around a call is the setup that call paid.
_CONNECT = threading.local()
# Sessions keep connections open per origin. The pool holds up to this many idle connections,
# enough for the concurrent callers one host gets.
POOL_MAXSIZE = 64
_SESSIONS: dict[str, requests.Session] = {}
_SESSIONS_LOCK = threading.Lock()


def connect_ms() -> float:
    """Connection setup time this thread has paid so far, in ms."""
    return getattr(_CONNECT, "ms", 0.0)


def _timed(base: type) -> type:
    class Timed(base):
        def connect(self) -> None:
            start = time.monotonic()
            try:
                super().connect()
            finally:
                _CONNECT.ms = connect_ms() + (time.monotonic() - start) * 1000

    return Timed


class _TimedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _timed(HTTPConnection)


class _TimedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _timed(HTTPSConnection)


class _TimedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _TimedHTTPConnectionPool,
            "https": _TimedHTTPSConnectionPool,
        }


def _session(url: str) -> requests.Session:
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(origin)
        if session is None:
            session = requests.Session()
            adapter = _TimedAdapter(pool_maxsize=POOL_MAXSIZE)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            _SESSIONS[origin] = session
        return session


def warm(url: str) -> None:
    """Open the kept-open connection to the url's host without sending a request. The connection goes back to
    the pool, so the next request to that host reuses it."""
    req = requests.Request("GET", url).prepare()
    pool = _session(url).get_adapter(url).get_connection_with_tls_context(req, verify=True)
    conn = pool._get_conn()
    try:
        if conn.sock is None:
            conn.connect()
    finally:
        pool._put_conn(conn)


def http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    body_encoding: str = "json",
    timeout: int = HTTP_TIMEOUT_SEC,
) -> tuple[int, Any, int]:
    """Returns (status, json_or_text, elapsed_ms). Raises on network errors
    so callers can decide whether to retry.

    elapsed_ms runs from sending the request to receiving the whole body,
    with this call's connection setup taken out. A kept-open connection
    therefore pays nothing for setup, and a new one pays only its own
    round trip.

    When a `capture_http_calls()` context is active, every call here is
    also appended to the active trace buffer as a fully redacted
    `RawHttpCall`. Adapters don't need to know — the capture is
    transparent."""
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
    # "Error 1010: Access denied" for the default Python UA. A
    # mainstream desktop UA passes their bot filters reliably and is also
    # the right thing to do for any benchmark talking to public APIs.
    hdrs.setdefault(
        "User-Agent",
        "openbenchmarks-lookalikes/0.1 (+https://openbenchmarks.com/lookalikes)",
    )

    setup_before = connect_ms()
    start = time.monotonic()
    resp = _session(url).request(method.upper(), url, headers=hdrs, data=data, timeout=timeout)
    response_text = resp.content.decode("utf-8", errors="replace")
    elapsed_ms = int((time.monotonic() - start) * 1000 - (connect_ms() - setup_before))
    try:
        parsed: Any = json.loads(response_text)
    except json.JSONDecodeError:
        parsed = response_text
    status = resp.status_code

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

    return status, parsed, elapsed_ms
