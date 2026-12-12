"""StartupSeeker adapter: rank lookalikes by the seed's domain."""

from typing import Any

from ..models import RunResult, Seed
from ..spec_runner import run_from_spec
from ..tool_specs import build_spec


def request(ctx: dict[str, Any]) -> None:
    ctx["vars"]["limit"] = max(1, min(ctx["k"], 100))


SPEC = build_spec("startupseeker", {
    "base_url": "https://startup-seeker.com",
    "requires_seed_domain": True,
    "auth": [{"header": "Authorization", "env": "STARTUPSEEKER_API_KEY", "value_prefix": "Bearer "}],
    "request": {
        "method": "POST",
        "path": "/api/v4/startups/search",
        "body": {
            "similar_to": "$seed_domain",
            "fields": ["name", "domain", "description"],
            "limit": "$limit",
        },
    },
    "response": {
        "candidates_path": ["data"],
        "item": {
            "name": "name",
            "domain": "domain",
            "description": "description",
            "extra": {"similarity": "_similarity"},
        },
    },
    "hooks": {"build_request": request},
})
VENDOR_SLUG = SPEC.slug
VENDOR_NAME = SPEC.name
CONFIGS: list[dict[str, Any]] = SPEC.configs


def run(seed: Seed, k: int, config: dict[str, Any]) -> RunResult:
    return run_from_spec(SPEC, seed, k, config)
