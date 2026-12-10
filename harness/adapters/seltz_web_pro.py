"""Seltz web search on the pro tier.

The same query as the `seltz` setup (anchor + capabilities), sent with `scope: web` instead of
`companies`. The web scope returns company profiles and plain web pages together. A profile is
read like the companies scope (`seltz.parse_companies`). A plain page's company is the page's
own site: name and domain are the registrable domain of the page URL, and the description is
the page title plus its first prose. Pages on profile sites (LinkedIn, Crunchbase, ...) carry no
company of their own and are skipped. The spec runner then removes the seed and keeps the first
of several pages from one site.
"""
from __future__ import annotations

from typing import Any

from ..models import Candidate, RunResult, Seed
from ..spec_runner import run_from_spec
from ..tool_specs import build_spec
from .seltz import _details, _host, _name, _section, build_query, parse_companies

# Public suffixes with two labels, so `jobs.acme.co.uk` resolves to `acme.co.uk`, not `co.uk`.
_TWO_LEVEL_SUFFIXES = {"co.uk", "org.uk", "ac.uk", "com.au", "co.jp", "com.br", "co.in", "com.cn", "co.kr",
                       "com.sg", "co.nz", "com.mx", "co.za", "com.tr", "com.hk", "com.tw", "co.id", "com.ar"}


def _registrable_domain(host: str) -> str:
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_LEVEL_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _page_text(content: str, limit: int = 600) -> str | None:
    """The first prose of a web page: lines that are not headings, bullets or blank, up to `limit` chars."""
    out: list[str] = []
    size = 0
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "* ", "- ", "|", "!", "[")):
            continue
        out.append(stripped)
        size += len(stripped)
        if size >= limit:
            break
    text = " ".join(" ".join(out).split())
    return text[:limit] or None


def parse_web(raw_items: list[Any], ctx: dict[str, Any]) -> list[Candidate]:
    """transform_candidates: a company profile is parsed like the companies scope; a plain page
    becomes its own site."""
    candidates: list[Candidate] = []
    for doc in raw_items:
        if not isinstance(doc, dict):
            continue
        content = doc.get("content") or ""
        if not isinstance(content, str):
            continue
        if _section(content, "Company Details") and _host(_details(content).get("website")):
            candidates.extend(parse_companies([doc], ctx))
            continue
        host = _host(doc.get("url"))
        if not host:
            continue
        domain = _registrable_domain(host)
        title = _name(content)
        prose = _page_text(content)
        description = ". ".join(part for part in (title, prose) if part) or None
        candidates.append(
            Candidate(
                name=domain,
                domain=domain,
                description=description,
                extra={"source_url": doc.get("url"), "page_title": title or None,
                       "published_date": doc.get("published_date")},
            )
        )
    return candidates


SPEC = build_spec("seltz-web-pro", {
    "base_url": "https://api.seltz.ai/v1",
    "requires_seed_domain": False,
    "timeout_sec": 180,
    "auth": [{"header": "x-api-key", "env": "SELTZ_API_KEY"}],
    "request": {
        "method": "POST",
        "path": "/search",
        "body": {
            "query": "$query",          # composed from the seed's anchor + capabilities (build_query)
            "scope": "web",             # web pages, company and people profiles together
            "tier": "pro",              # the quality-oriented tier (Seltz's default when unset)
            "max_results": "$k",        # benchmark depth (K=100)
        },
    },
    "response": {"candidates_path": ["documents"]},
    "hooks": {"build_request": build_query, "transform_candidates": parse_web},
})
VENDOR_SLUG = SPEC.slug
VENDOR_NAME = SPEC.name
CONFIGS: list[dict[str, Any]] = SPEC.configs


def run(seed: Seed, k: int, config: dict[str, Any]) -> RunResult:
    return run_from_spec(SPEC, seed, k, config)
