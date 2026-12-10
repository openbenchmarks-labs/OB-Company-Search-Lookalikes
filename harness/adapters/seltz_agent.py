"""Seltz Agent API adapter: an agent that researches a seed's lookalikes at request time.

The Agent API (https://docs.seltz.ai/agent/reference) runs asynchronously:
  1. POST /v1/agent/runs with the query, a pinned effort and an output schema -> run id
     (status pending or running)
  2. GET  /v1/agent/runs/{id} every POLL_SEC until the run leaves pending/running

The input is the seed's authored query with the count stated up front, the same string the
Parallel Task API receives (`parallel_task.build_input`). The output schema asks for up to K
companies with name, domain and description, most similar first. It is the schema the Exa Agent
runs use, so both agents get the same request; it is written out here until an Exa Agent adapter
shares it. A short list is scored as misses, like any tool that returns fewer than K.

A run that ends in any status other than `completed` (failed, internal_error, cancelled), or is
still running after MAX_WAIT_SEC, is a failed cell, not an empty answer.

Effort is pinned per setup. List prices per run (docs.seltz.ai/pricing): low $0.25, medium $0.50,
high $1.00, max $2.00. The run reply carries no billed amount, so the cell records the list price
for its effort.

Latency is our clock, like every other setup's: from the create call Seltz accepts to the poll
reply that shows the run finished, without connection setup or our failed poll calls. Polling
every second adds up to a second. Seltz's own run time (created_at to completed_at) is kept beside
it as a check.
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
from .parallel_task import build_input

BASE_URL = "https://api.seltz.ai/v1"
DEFAULT_EFFORT = "max"
USD_PER_RUN = {"low": 0.25, "medium": 0.50, "high": 1.00, "max": 2.00}
POLL_SEC = 1
MAX_WAIT_SEC = 3600  # a max-effort run is documented at 30+ minutes
POLL_RETRY_PAUSE_SEC = 5
# Many cells start at once, so a 429 or a passing 5xx on the create call is retried with a
# growing wait before the cell is given up.
CREATE_RETRY_STATUSES = {429, 500, 502, 503, 504}
CREATE_ATTEMPTS = 6
CREATE_BACKOFF_SEC = (2, 4, 8, 16, 32)
ACTIVE_STATUSES = {"pending", "running"}

COMPANY_FIELDS = {
    "name": {"type": "string", "description": "The company's name."},
    "domain": {
        "type": "string",
        "description": "The company's primary website domain, for example stripe.com. Not a LinkedIn or Crunchbase URL.",
    },
    "description": {
        "type": "string",
        "description": "One to three sentences on what the company sells and to whom.",
    },
}


def output_schema(k: int) -> dict[str, Any]:
    """The companies list schema, the same one the Exa Agent runs send."""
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
    """The create-run body. `output_schema` is an OpenAI-style response_format object."""
    return {
        "query": build_input(seed, k),
        "effort": config.get("effort", DEFAULT_EFFORT),
        "output_schema": {"type": "json_schema", "json_schema": {"name": "companies", "schema": output_schema(k)}},
    }


def _server_seconds(body: dict[str, Any]) -> float | None:
    """Seltz's run time from the run's created_at and completed_at."""
    try:
        start, end = (datetime.fromisoformat(str(body[f]).replace("Z", "+00:00")) for f in ("created_at", "completed_at"))
    except (KeyError, TypeError, ValueError):
        return None
    return (end - start).total_seconds()


TOOL = load_tool("seltz-agent")
VENDOR_SLUG = TOOL.tool
VENDOR_NAME = TOOL.name
CONFIGS: list[dict[str, Any]] = TOOL.configs


def run(seed: Seed, k: int, config: dict[str, Any]) -> RunResult:
    headers = {"x-api-key": require_env("SELTZ_API_KEY")["SELTZ_API_KEY"]}
    effort = config.get("effort", DEFAULT_EFFORT)
    create_retries = 0
    for attempt in range(CREATE_ATTEMPTS):
        # A refused create was our request, so the clock starts again at each try: it runs from the create Seltz accepts.
        started, setup_before = time.monotonic(), connect_ms()
        status, body, _ = http_request("POST", f"{BASE_URL}/agent/runs", headers=headers,
                                       body=build_request(seed, k, config), timeout=120)
        if status not in CREATE_RETRY_STATUSES or attempt == CREATE_ATTEMPTS - 1:
            break
        create_retries += 1
        time.sleep(CREATE_BACKOFF_SEC[min(attempt, len(CREATE_BACKOFF_SEC) - 1)] + random.uniform(0, 1))
    if status >= 300 or not isinstance(body, dict) or not body.get("id"):
        return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], config, [],
                         int((time.monotonic() - started) * 1000 - (connect_ms() - setup_before)),
                         error=f"create HTTP {status}: {str(body)[:200]}", requested_k=k)

    run_id = body["id"]
    poll_errors: list[str] = []
    ours_ms = 0.0  # each dropped poll call and the pause after it: a failed try of ours, left out
    while body.get("status") in ACTIVE_STATUSES and time.monotonic() - started < MAX_WAIT_SEC:
        time.sleep(POLL_SEC)
        poll_started = time.monotonic()
        try:
            status, polled, _ = http_request("GET", f"{BASE_URL}/agent/runs/{run_id}", headers=headers, timeout=120)
        except (TimeoutError, OSError) as exc:  # socket timeout, connection reset
            poll_errors.append(f"{type(exc).__name__}: {exc}")
            time.sleep(POLL_RETRY_PAUSE_SEC)
            ours_ms += (time.monotonic() - poll_started) * 1000
            continue
        if status >= 300 or not isinstance(polled, dict):
            poll_errors.append(f"poll HTTP {status}: {str(polled)[:200]}")
            continue
        body = polled

    wall_ms = int((time.monotonic() - started) * 1000 - (connect_ms() - setup_before))
    elapsed_ms = int(wall_ms - ours_ms)
    server_seconds = _server_seconds(body)
    out_config = {**config, "run_id": run_id, "wall_ms": wall_ms, "latency_basis": "harness",
                  "vendor_clock_ms": None if server_seconds is None else int(server_seconds * 1000),
                  "status": body.get("status"), "stop_reason": body.get("stop_reason"),
                  **({"create_retries": create_retries} if create_retries else {}),
                  **({"poll_errors": poll_errors[-5:]} if poll_errors else {})}
    if body.get("status") != "completed":
        detail = body.get("error") or body.get("stop_reason") or body.get("status")
        return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], out_config, [], elapsed_ms,
                         error=f"run {body.get('status')}: {str(detail)[:200]}", requested_k=k)

    output = body.get("output") or {}
    structured = output.get("structured") if isinstance(output, dict) else None
    rows = structured.get("companies") if isinstance(structured, dict) else None
    if not isinstance(rows, list):
        return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], out_config, [], elapsed_ms,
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
    return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], out_config, take_top(kept, k), elapsed_ms,
                     cost_usd=USD_PER_RUN.get(effort), requested_k=k, duplicates_removed=duplicates, sent_count=sent)
