"""The board derives relevant per $1 at 100 and p50 / p99 latency from the cells."""
from judge.leaderboard import recompute_leaderboard


def _cell(seed: str, latency_ms: int, relevant: int, cost_usd: float) -> dict:
    return {"dataset_slug": "d", "seed_slug": seed, "provider_slug": "v", "provider_name": "V",
            "precision_at_k": relevant, "relevant_count_at_100": relevant, "relevant_count": relevant,
            "latency_ms": latency_ms, "cost_usd": cost_usd, "returned_count": 100}


def _board_row() -> dict:
    snap = {"seeds": [{}] * 3,
            "seed_vendors": [_cell("a", 1000, 50, 0.5), _cell("b", 2000, 70, 0.5), _cell("c", 9000, 30, 0.5)],
            "leaderboard": []}
    recompute_leaderboard(snap, 100)
    return snap["leaderboard"][0]


def test_relevant_per_dollar_is_150_over_1_50() -> None:
    assert _board_row()["relevant_per_usd_at_100"] == 100.0


def test_p50_and_p99_latency_use_nearest_rank() -> None:
    row = _board_row()
    assert row["p50_latency_ms"] == 2000
    assert row["p99_latency_ms"] == 9000


# --------------------------------------------------------------------------- #
# Uncertainty: bootstrap interval per row, paired gap to the next row, tie groups
# --------------------------------------------------------------------------- #

def _scored(seed: str, tool: str, p: float) -> dict:
    return {"dataset_slug": "d", "seed_slug": seed, "provider_slug": tool, "provider_name": tool,
            "precision_at_k": p, "relevant_count": int(p), "returned_count": 100}


def _board(per_tool: dict[str, list[float]], n_resamples: int = 500) -> dict[str, dict]:
    cells = [_scored(f"s{i}", tool, p) for tool, ps in per_tool.items() for i, p in enumerate(ps)]
    snap = {"seeds": [{}] * max(len(ps) for ps in per_tool.values()), "seed_vendors": cells, "leaderboard": []}
    recompute_leaderboard(snap, 100, n_resamples=n_resamples)
    return {r["provider_slug"]: r for r in snap["leaderboard"]}


_NOISY = [10.0, 80.0, 35.0, 60.0, 20.0, 90.0, 45.0, 5.0, 70.0, 55.0]
_SLIGHTLY_BETTER = [p + 2 if i % 2 else p - 1 for i, p in enumerate(_NOISY)]   # +0.5 on average, noisy


def test_interval_contains_the_mean() -> None:
    row = _board({"a": _NOISY})["a"]
    assert row["avg_precision_at_k_ci_low"] <= row["avg_precision_at_k"] <= row["avg_precision_at_k_ci_high"]
    assert row["avg_precision_at_k_ci_low"] < row["avg_precision_at_k_ci_high"]


def test_board_is_reproducible() -> None:
    assert _board({"a": _NOISY, "b": _NOISY[::-1]}) == _board({"a": _NOISY, "b": _NOISY[::-1]})


def test_row_interval_does_not_depend_on_other_tools() -> None:
    alone = _board({"a": _NOISY})["a"]
    with_other = _board({"a": _NOISY, "b": [50.0] * 10})["a"]
    assert (alone["avg_precision_at_k_ci_low"], alone["avg_precision_at_k_ci_high"]) == (
        with_other["avg_precision_at_k_ci_low"], with_other["avg_precision_at_k_ci_high"])


def test_identical_tools_are_tied() -> None:
    rows = _board({"a": _NOISY, "b": list(_NOISY)})
    assert rows["a"]["tie_group"] == rows["b"]["tie_group"] == 1
    assert rows["a"]["rank_range"] == rows["b"]["rank_range"] == [1, 2]
    top = min(rows.values(), key=lambda r: r["rank"])
    assert top["distinguishable_from_next"] is False
    assert (top["gap_to_next_ci_low"], top["gap_to_next_ci_high"]) == (0.0, 0.0)


def test_small_noisy_gap_is_a_tie_but_rank_order_is_kept() -> None:
    rows = _board({"a": _SLIGHTLY_BETTER, "b": _NOISY})
    assert (rows["a"]["rank"], rows["b"]["rank"]) == (1, 2)
    assert rows["a"]["tie_group"] == rows["b"]["tie_group"]


def test_consistent_gap_is_distinguishable_even_when_small() -> None:
    """Paired by seed: +1 on every seed is a real gap, though the row intervals overlap."""
    rows = _board({"a": [p + 1 for p in _NOISY], "b": _NOISY})
    assert rows["a"]["avg_precision_at_k_ci_low"] < rows["b"]["avg_precision_at_k_ci_high"]
    assert rows["a"]["distinguishable_from_next"] is True


def test_clearly_better_tool_is_not_tied() -> None:
    rows = _board({"good": [p + 20 for p in _NOISY], "bad": _NOISY})
    assert rows["good"]["distinguishable_from_next"] is True
    assert rows["good"]["gap_to_next_ci_low"] > 0
    assert (rows["good"]["tie_group"], rows["bad"]["tie_group"]) == (1, 2)
    assert (rows["good"]["rank_range"], rows["bad"]["rank_range"]) == ([1, 1], [2, 2])
    assert rows["bad"]["distinguishable_from_next"] is None       # last row has no next


def test_ties_chain_through_adjacent_rows() -> None:
    rows = _board({"a": [p + 20 for p in _NOISY], "b": _SLIGHTLY_BETTER, "c": _NOISY})
    assert rows["a"]["tie_group"] == 1
    assert rows["b"]["tie_group"] == rows["c"]["tie_group"] == 2
    assert rows["c"]["rank_range"] == [2, 3]


def test_paired_gap_uses_only_shared_seeds() -> None:
    cells = [_scored(f"s{i}", "a", p + 20) for i, p in enumerate(_NOISY)]
    cells += [_scored(f"s{i}", "b", p) for i, p in enumerate(_NOISY[:4])]
    snap = {"seeds": [{}] * 10, "seed_vendors": cells, "leaderboard": []}
    recompute_leaderboard(snap, 100, n_resamples=200)
    top = snap["leaderboard"][0]
    assert top["seeds_shared_with_next"] == 4
    assert (top["gap_to_next_ci_low"], top["gap_to_next_ci_high"]) == (20.0, 20.0)


def test_one_shared_seed_is_never_distinguishable() -> None:
    snap = {"seeds": [{}], "leaderboard": [],
            "seed_vendors": [_scored("s0", "a", 90.0), _scored("s0", "b", 10.0)]}
    recompute_leaderboard(snap, 100, n_resamples=50)
    top = snap["leaderboard"][0]
    assert top["distinguishable_from_next"] is False
    assert snap["leaderboard"][1]["tie_group"] == top["tie_group"]


def test_reversed_gap_on_shared_seeds_is_a_tie_not_a_separation() -> None:
    """A ranks above B on its own seeds, but B errored on A's best seeds and beats A by 15 on
    every seed they share. The board must not call A clearly better."""
    a = [90.0, 85.0, 88.0, 92.0, 87.0, 40.0, 42.0, 38.0, 41.0, 39.0]
    cells = [_scored(f"s{i}", "a", p) for i, p in enumerate(a)]
    cells += [_scored(f"s{i}", "b", a[i] + 15) for i in range(5, 10)]
    snap = {"seeds": [{}] * 10, "seed_vendors": cells, "leaderboard": []}
    recompute_leaderboard(snap, 100, n_resamples=200)
    top, second = snap["leaderboard"]
    assert (top["provider_slug"], second["provider_slug"]) == ("a", "b")   # rank order unchanged
    assert top["gap_to_next_ci_high"] < 0
    assert top["distinguishable_from_next"] is False
    assert top["gap_reversed_on_shared"] is True
    assert top["tie_group"] == second["tie_group"]
    assert top["rank_range"] == second["rank_range"] == [1, 2]


def test_too_few_shared_seeds_is_never_distinguishable() -> None:
    """Four shared seeds, A wins by 20 on each: a zero-width interval, but below the minimum."""
    cells = [_scored(f"s{i}", "a", p + 20) for i, p in enumerate(_NOISY[:4])]
    cells += [_scored(f"s{i}", "b", p) for i, p in enumerate(_NOISY[:4])]
    snap = {"seeds": [{}] * 4, "seed_vendors": cells, "leaderboard": []}
    recompute_leaderboard(snap, 100, n_resamples=200)
    top = snap["leaderboard"][0]
    assert top["gap_to_next_ci_low"] == 20.0
    assert top["distinguishable_from_next"] is False
    assert top["gap_reversed_on_shared"] is False
