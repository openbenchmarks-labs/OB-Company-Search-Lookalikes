"""ZoomInfo adapter: company similarity through the `gtm` CLI.

The seed is resolved to its ZoomInfo company id from the seed's website
(`gtm companies enrich --domain`), then `gtm companies similar --id` lists its
look-alikes. A name lookup matched other companies with the same name, so the
name is never used. A website ZoomInfo cannot match leaves the cell with no
candidates, which scores 0.

The enrich lookup spends ZoomInfo data credits; the similar call is free.

The native endpoint returns a fixed, non-paginated top 25.  Its results have
no company website or description, so the benchmark records only its own
attributes; it does not enrich candidates in a second call.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from typing import Any

from ..http_client import record_vendor_call
from ..models import Candidate, RunResult, Seed, take_top
from ..tool_specs import load_tool

TOOL = load_tool("zoominfo")
VENDOR_SLUG = TOOL.tool
VENDOR_NAME = TOOL.name
CONFIGS: list[dict[str, Any]] = TOOL.configs
MAX_RESULTS = 25
# ZoomInfo rate-limits a call that follows the enrich lookup within a second.
PAUSE_AFTER_ENRICH_SEC = 1.2


def _gtm(args: list[str]) -> tuple[subprocess.CompletedProcess[str], Any, int]:
    started = time.monotonic()
    completed = subprocess.run(["gtm", *args, "--format", "json"], text=True, capture_output=True, timeout=90, check=False)
    elapsed_ms = round((time.monotonic() - started) * 1000)
    try:
        payload: Any = json.loads(completed.stdout) if completed.stdout.strip() else {"stderr": completed.stderr.strip()}
    except json.JSONDecodeError:
        payload = {"stdout": completed.stdout, "stderr": completed.stderr}
    return completed, payload, elapsed_ms


def _company_id(payload: Any) -> str | None:
    """The id from `gtm companies enrich`: one record, or a list of them, each with the
    company under `data` (`{"success": true, "data": {"id": ...}}`) or flat (`{"id": ...}`).
    CLI 2.x wraps each input as `{"company_1": {"success": ..., "data": {...}}}`."""
    record = payload[0] if isinstance(payload, list) and payload else payload
    if isinstance(record, dict) and "data" not in record and "id" not in record:
        inner = [v for v in record.values() if isinstance(v, dict) and ("data" in v or "id" in v)]
        record = inner[0] if inner else record
    if not isinstance(record, dict):
        return None
    data = record.get("data") if isinstance(record.get("data"), dict) else record
    company_id = data.get("id")
    return str(company_id) if company_id else None


def run(seed: Seed, k: int, config: dict[str, Any]) -> RunResult:
    if not shutil.which("gtm"):
        return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], config, [], 0,
                         error="gtm CLI is not installed", requested_k=k, max_results=MAX_RESULTS)
    company_id = config.get("zoominfo_company_id")
    if not company_id:
        completed, payload, elapsed_ms = _gtm(["companies", "enrich", "--domain", seed.seed_domain, "--fields", "name"])
        record_vendor_call(
            method="CLI", url="gtm companies enrich", request_body={"domain": seed.seed_domain, "fields": ["name"]},
            response_status=0 if completed.returncode == 0 else completed.returncode,
            response_body=payload, elapsed_ms=elapsed_ms,
        )
        if completed.returncode != 0:
            return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], config, [], elapsed_ms,
                             error=f"gtm enrich exited {completed.returncode}: {completed.stderr.strip()[:200]}",
                             requested_k=k, max_results=MAX_RESULTS)
        company_id = _company_id(payload)
        if not company_id:
            return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], config, [], 0,
                             requested_k=k, max_results=MAX_RESULTS)
    time.sleep(PAUSE_AFTER_ENRICH_SEC)
    completed, payload, elapsed_ms = _gtm(["companies", "similar", "--id", str(company_id)])
    record_vendor_call(
        method="CLI", url="gtm companies similar", request_body={"zoominfo_company_id": company_id},
        response_status=0 if completed.returncode == 0 else completed.returncode,
        response_body=payload, elapsed_ms=elapsed_ms,
    )
    if completed.returncode != 0:
        return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], config, [], elapsed_ms,
                         error=f"gtm exited {completed.returncode}: {completed.stderr.strip()[:200]}",
                         requested_k=k, max_results=MAX_RESULTS)
    rows = payload.get("lookalikes", []) if isinstance(payload, dict) else []
    candidates: list[Candidate] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
        name = attrs.get("companyName") or row.get("companyName")
        if not isinstance(name, str) or not name.strip():
            continue
        candidates.append(Candidate(
            name=name.strip(),
            rank=attrs.get("rank") or row.get("rank"),
            extra={
                "zoominfo_company_id": row.get("zoominfoCompanyId") or row.get("id"),
                "similarity_score": attrs.get("score") or row.get("score"),
                "industry": attrs.get("industry"),
                "revenue_range": attrs.get("revenueRange"),
                "employee_range": attrs.get("employeeRange"),
                "country": attrs.get("country"),
            },
        ))
    candidates.sort(key=lambda c: c.rank if isinstance(c.rank, int) else 10**9)
    return RunResult(seed.seed_slug, VENDOR_SLUG, config["name"], config,
                     take_top(candidates, min(k, MAX_RESULTS)), elapsed_ms,
                     requested_k=k, max_results=MAX_RESULTS)
