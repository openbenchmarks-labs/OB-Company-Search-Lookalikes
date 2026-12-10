"""Seltz company search on the base tier.

The `seltz` setup with `tier: base` (Seltz's latency-oriented tier) in the request. Same query,
scope and parsing as `seltz.py`.
"""
from __future__ import annotations

from typing import Any

from ..models import RunResult, Seed
from ..spec_runner import run_from_spec
from ..tool_specs import build_spec
from .seltz import build_query, parse_companies

SPEC = build_spec("seltz-companies-base", {
    "base_url": "https://api.seltz.ai/v1",
    "requires_seed_domain": False,
    "timeout_sec": 180,
    "auth": [{"header": "x-api-key", "env": "SELTZ_API_KEY"}],
    "request": {
        "method": "POST",
        "path": "/search",
        "body": {
            "query": "$query",          # composed from the seed's anchor + capabilities (build_query)
            "scope": "companies",       # Seltz's companies vertical, as the `seltz` setup
            "tier": "base",             # the latency-oriented tier
            "max_results": "$k",        # benchmark depth (K=100)
        },
    },
    "response": {"candidates_path": ["documents"]},
    "hooks": {"build_request": build_query, "transform_candidates": parse_companies},
})
VENDOR_SLUG = SPEC.slug
VENDOR_NAME = SPEC.name
CONFIGS: list[dict[str, Any]] = SPEC.configs


def run(seed: Seed, k: int, config: dict[str, Any]) -> RunResult:
    return run_from_spec(SPEC, seed, k, config)
