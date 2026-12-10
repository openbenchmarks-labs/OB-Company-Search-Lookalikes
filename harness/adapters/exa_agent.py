"""Exa Agent API adapter: an agent that researches a seed's lookalikes at request time.

Exa's Agent API (https://docs.exa.ai/reference/agent-api) runs a web-research agent
asynchronously, like the Parallel Task API:
  1. POST /agent/runs with the query, a pinned effort and an output schema -> run id
     (status queued/running)
  2. GET  /agent/runs/{id} every POLL_SEC seconds until the run is completed, failed or cancelled

The input is the seed's authored query with the count stated up front, the same string the
Parallel Task API receives (`parallel_task.build_input`). The output schema asks for up to K
companies with name, domain and description, most similar first, bounded with `maxItems` as
Exa's docs advise. A short list is scored as misses, like any tool that returns fewer than K.

The effort is pinned: the default "auto" is metered up to a $5 per-run ceiling. Fixed-effort
prices per request (Exa docs, 26 Nov 2026): minimal $0.012, low $0.025, medium $0.10,
high $0.50, xhigh $1.00. The cell records what Exa billed (`costDollars`), falling back to
that table.

Auth is a bearer token (`Authorization: Bearer <EXA_API_KEY>`), unlike /search, which takes
`x-api-key`. The raw file records both calls with the header redacted. The run's per-field
citations stay in the raw file; the judges see only name, domain and description.
"""
from __future__ import annotations

import random
import time
from datetime import datetime
from typing import Any

from ..http_client import connect_ms, http_request, require_env
from ..models import Candidate, RunResult, Seed, take_top
from ..spec_runner import _without_duplicates, _without_seed
from ..tool_specs import load_tool
from .model_only import normalize_domain
from .parallel_task import COMPANY_FIELDS, build_input

BASE_URL = "https://api.exa.ai"
DEFAULT_EFFORT = "medium"
# https://docs.exa.ai/reference/agent-api, "Effort": USD per request at a fixed effort.
USD_PER_RUN = {"minimal": 0.012, "low": 0.025, "medium": 0.10, "high": 0.50, "xhigh": 1.00}
POLL_SEC = 5
MAX_WAIT_SEC = 1800
POLL_RETRY_PAUSE_SEC = 5
# Run creation is rate limited per team, and many cells start at once, so a 429 or a transient
# 5xx on the create call is retried with a growing wait before the cell is given up.
CREATE_RETRY_STATUSES = {429, 500, 502, 503, 504}
CREATE_ATTEMPTS = 6
CREATE_BACKOFF_SEC = (2, 4, 8, 16, 32)
ACTIVE_STATUSES = {"queued", "running", "pending", "in_progress"}


def output_schema(k: int) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "companies": {
                "type": "array",
                "description": (f"Up to {k} real companies most similar to the seed company, ranked most similar first. "
                                "Exclude the seed company itself, its parent and its subsidiaries."),
                "maxItems": k,
                "items": {
                    "type": "object",
                    "properties": COMPANY_FIELDS,
                    "required": list(COMPANY_FIELDS),
                    "additionalProperties": False,
                },
            }
        },
        "required": ["companies"],
        "additionalProperties": False,
    }


def build_request(seed: Seed, k: int, config: dict[str, Any]) -> dict[str, Any]:
    """The create-run body. `outputSchema` is camel-cased on this endpoint (snake_case on /search)."""
    return {"query": build_input(seed, k), "effort": config.get("effort", DEFAULT_EFFORT), "outputSchema": output_schema(k)}


def _server_seconds(body: dict[str, Any]) -> float | None:
    """Exa's own run time, from the run's createdAt and completedAt."""
    try:
        start, end = (datetime.fromisoformat(str(body[f]).replace("Z", "+00:00")) for f in ("createdAt", "completedAt"))
    except (KeyError, TypeError, ValueError):
        return None
    return (end - start).total_seconds()


def _billed_usd(body: dict[str, Any], effort: str) -> float | None:
    cost = body.get("costDollars")
    if isinstance(cost, dict) and isinstance(cost.get("total"), (int, float)):
        return float(cost["total"])
    if isinstance(cost, (int, float)):
        return float(cost)
    return USD_PER_RUN.get(effort)


TOOL = load_tool("exa-agent")
VENDOR_SLUG = TOOL.tool
VENDOR_NAME = TOOL.name
CONFIGS: list[dict[str, Any]] = TOOL.configs


def run(seed: Seed, k: int, config: dict[str, Any]) -> RunResult:
    key = require_env("EXA_API_KEY")["EXA_API_KEY"]
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    effort = config.get("effort", DEFAULT_EFFORT)
    create_retries = 0
    for attempt in range(CREATE_ATTEMPTS):
        # A create Exa turns away (rate limit, 5xx) is a try of ours, so the clock starts again at each create.
        started, setup_before = time.monotonic(), connect_ms()
        status, body, _ = http_request("POST", f"{BASE_URL}/agent/runs", headers=headers,
                                       body=build_request(seed, k, config), timeout=120)
        if status not in CREATE_RETRY_STATUSES or attempt == CREATE_ATTEMPTS - 1:
            break
        create_retries += 1
        time.sleep(CREATE_BACKOFF_SEC[min(attempt, len(CREATE_BACKOFF_SEC) - 1)] + random.uniform(0, 1))
    if status >= 300 or not isinstance(body, dict) or not body.get("id"):
        return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], config, [],
                         int((time.monotonic() - started) * 1000),
                         error=f"create HTTP {status}: {str(body)[:200]}", requested_k=k)

    run_id = body["id"]
    poll_errors: list[str] = []
    ours_ms = 0.0  # each dropped poll call and the pause after it: a failed try of ours, left out like any other
    while body.get("status") in ACTIVE_STATUSES and time.monotonic() - started < MAX_WAIT_SEC:
        time.sleep(POLL_SEC)
        poll_started = time.monotonic()
        try:
            status, polled, _ = http_request("GET", f"{BASE_URL}/agent/runs/{run_id}", headers=headers, timeout=120)
        except (TimeoutError, OSError) as exc:  # socket timeout, URLError, connection reset
            poll_errors.append(f"{type(exc).__name__}: {exc}")
            time.sleep(POLL_RETRY_PAUSE_SEC)
            ours_ms += (time.monotonic() - poll_started) * 1000
            continue
        if status >= 300 or not isinstance(polled, dict):
            poll_errors.append(f"poll HTTP {status}: {str(polled)[:200]}")
            continue
        body = polled

    wall_ms = int((time.monotonic() - started) * 1000 - (connect_ms() - setup_before))
    # Our clock, like every other setup's: from the accepted create to the poll reply carrying the finished run,
    # without connection setup or our dropped poll calls. Exa's own run time is kept beside it as a check.
    elapsed_ms = int(wall_ms - ours_ms)
    server_seconds = _server_seconds(body)
    cfg = {**config, "run_id": run_id, "wall_ms": wall_ms, "latency_basis": "harness",
           "vendor_clock_ms": None if server_seconds is None else int(server_seconds * 1000),
           **({"create_retries": create_retries} if create_retries else {}),
           "status": body.get("status"), "stop_reason": body.get("stopReason"),
           "usage": body.get("usage"), "cost_dollars": body.get("costDollars"),
           **({"poll_errors": poll_errors[-5:]} if poll_errors else {})}
    if body.get("status") != "completed":
        detail = body.get("error") or body.get("stopReason") or body.get("status")
        return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], cfg, [], elapsed_ms,
                         error=f"run {body.get('status')}: {str(detail)[:200]}", requested_k=k)
    output = body.get("output") or {}
    structured = output.get("structured") if isinstance(output, dict) else None
    rows = structured.get("companies") if isinstance(structured, dict) else None
    if not isinstance(rows, list):
        return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], cfg, [], elapsed_ms,
                         error="run completed without a companies list in output.structured", requested_k=k)

    listed = [
        Candidate(
            name=str(row.get("name") or "").strip(),
            domain=normalize_domain(row.get("domain")),
            description=(str(row.get("description") or "").strip() or None),
        )
        for row in rows
        if isinstance(row, dict) and (row.get("name") or row.get("domain"))
    ]
    sent = len(listed)
    kept, duplicates = _without_duplicates(_without_seed(listed, seed))
    return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], cfg, take_top(kept, k), elapsed_ms,
                     cost_usd=_billed_usd(body, effort), requested_k=k, duplicates_removed=duplicates, sent_count=sent)
