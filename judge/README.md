# judge

Decides which returned companies are real lookalikes and builds the board. No tool or HTTP code lives here.

- `llm_judge.py` — The judge prompt and the three-model judge panel. A company counts as relevant when it matches the seed's anchor and at least one capability, by majority vote.
- `metrics.py` — Scores for one cell: Precision@K (the main score), recall, nDCG, MAP and MRR.
- `leaderboard.py` — Rolls the cells up into one board row per tool: average precision, cost, relevant companies per dollar and latency. A seed the tool answered with an empty list counts as 0; other failures stay out of the averages and are counted (`seeds_zeroed`, `seeds_excluded`). Each row also gets a 95% bootstrap interval on avg Precision@K over its seeds (`avg_precision_at_k_ci_low` / `_high`), a paired bootstrap interval on its gap to the next row over the seeds both were scored on (`gap_to_next_ci_low` / `_high`, `seeds_shared_with_next`, `distinguishable_from_next`, true only when the gap favours the higher row on at least 5 shared seeds; `gap_reversed_on_shared` when it clearly favours the lower row, which can happen when a tool has error cells), and a `tie_group` / `rank_range` of adjacent rows whose gaps are not distinguishable. Ranks and existing fields are unchanged; resamples (default 2,000) and the RNG seed are arguments of `recompute_leaderboard`.
- `tests/` — Offline tests for the judge panel, metrics and board.
