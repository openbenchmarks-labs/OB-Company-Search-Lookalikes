"""Parallel Task API on the pro processor, with the count in the schema.

The same request as `parallel_task_core.py`; the only difference between the two setups is the
processor. Everything else, timing included, is `parallel_task.run_task`.
"""
from __future__ import annotations

from typing import Any

from ..models import RunResult, Seed
from ..tool_specs import load_tool
from .parallel_task import run_task

TOOL = load_tool("parallel-task-pro")
VENDOR_SLUG = TOOL.tool
VENDOR_NAME = TOOL.name
CONFIGS: list[dict[str, Any]] = TOOL.configs


def run(seed: Seed, k: int, config: dict[str, Any]) -> RunResult:
    return run_task(TOOL, seed, k, config)
