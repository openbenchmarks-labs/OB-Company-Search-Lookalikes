"""Latency pass: one timed call per (setup, seed), setups one after another.

Each setup first opens its vendor host's connection without sending a request, then times every seed in turn.
No judge runs and no grade is written. Each finished call is saved as
<out>/<setup>__<...>/<seed>.json; a file that already exists is skipped, so an interrupted pass
resumes with the same --out. write_summary turns those files into latency.md and latency.json.
"""
from __future__ import annotations

import json
import math
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .http_client import capture_http_calls, connect_ms, warm
from .models import RunResult, Seed
from .snapshot import raw_http_call_to_dict

Runner = Callable[[Seed, int, dict[str, Any]], RunResult]


@dataclass(frozen=True)
class Setup:
    label: str  # "<vendor>/<config>"
    run: Runner
    config: dict[str, Any]
    warm_url: str | None  # the vendor's base URL; None when the adapter declares no host


def _seed_path(out: Path, label: str, seed: Seed) -> Path:
    return out / label.replace("/", "__") / f"{seed.seed_slug}.json"


def _timed_call(setup: Setup, seed: Seed, k: int) -> dict[str, Any]:
    before = connect_ms()
    start = time.monotonic()
    with capture_http_calls() as calls:
        run = setup.run(seed, k, setup.config)
    wall_ms = (time.monotonic() - start) * 1000 - (connect_ms() - before)
    return {
        "setup": setup.label,
        "seed_slug": seed.seed_slug,
        "status": "error" if run.error else "ok",
        "error": run.error,
        "latency_ms": run.latency_ms,
        "wall_ms": round(wall_ms, 1),
        "cost_usd": run.cost_usd,
        "candidates": [{"name": c.name, "domain": c.domain, "description": c.description}
                       for c in run.candidates],
        "vendor_calls": [raw_http_call_to_dict(c) for c in calls],
    }


def run_pass(seeds: Sequence[Seed], setups: Sequence[Setup], k: int, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for setup in setups:
        pending = [s for s in seeds if not _seed_path(out, setup.label, s).exists()]
        if not pending:
            print(f"[{setup.label}] done already, skipping")
            continue
        if setup.warm_url:
            warm(setup.warm_url)  # opens this setup's connection; sends no request and is not timed
        for seed in pending:
            rec = _timed_call(setup, seed, k)
            path = _seed_path(out, setup.label, seed)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"[{setup.label}] {seed.seed_slug:<28} {rec['status']:<5} "
                  f"call={rec['latency_ms']} ms wall={rec['wall_ms']} ms")
    write_summary(out)


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _p90(values: list[float]) -> float | None:
    """Nearest-rank 90th percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(0.9 * len(ordered)) - 1]


def write_summary(out: Path) -> None:
    by_setup: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(out.glob("*/*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        by_setup.setdefault(rec["setup"], []).append(rec)

    setups = []
    for label in sorted(by_setup):
        recs = by_setup[label]
        ok = [r for r in recs if r["status"] == "ok"]
        setups.append({
            "setup": label,
            "seeds": len(recs),
            "ok": len(ok),
            "errors": len(recs) - len(ok),
            "median_call_ms": _median([r["latency_ms"] for r in ok]),
            "p90_call_ms": _p90([r["latency_ms"] for r in ok]),
            "median_seed_ms": _median([r["wall_ms"] for r in ok]),
        })
    (out / "latency.json").write_text(json.dumps({"setups": setups}, indent=2) + "\n", encoding="utf-8")

    def secs(ms: float | None) -> str:
        return "-" if ms is None else f"{ms / 1000:.2f}"

    lines = [
        "# Latency pass",
        "",
        "Call latency is the vendor call the adapter timed, connection setup left out. Time per seed",
        "is the whole run for that seed, connection setup left out. Errors are counted but left out of",
        "the medians and percentiles. Percentiles are nearest-rank.",
        "",
        "| Setup | Seeds | OK | Errors | Median call (s) | P90 call (s) | Median time per seed (s) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for s in setups:
        lines.append(
            f"| {s['setup']} | {s['seeds']} | {s['ok']} | {s['errors']} | "
            f"{secs(s['median_call_ms'])} | {secs(s['p90_call_ms'])} | {secs(s['median_seed_ms'])} |"
        )
    (out / "latency.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
