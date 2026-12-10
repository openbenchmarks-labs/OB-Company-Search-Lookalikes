# data

No seed companies or run outputs are committed to this folder.

## Public vs. held-out evaluation sets

- **Public split:** 10 seed companies published on Hugging Face at [`openbenchmarks/OB-Company-Lookalikes`](https://huggingface.co/datasets/openbenchmarks/OB-Company-Lookalikes).
- **Held-out split (private):** The seed set used for the published leaderboard stays private so tools cannot tune to it.
- **Local runs:** The runner reads seed companies from `data/latest-lookalike.json` (gitignored) and writes scored results back under `data/`. Use `--mock` to test the pipeline without a seed file or API keys.

## Files and schema

`data/latest-lookalike.json` is a JSON object with:

| Field | Type | Description |
|---|---|---|
| `dataset_slug` | string | Name of the dataset or run. |
| `k` | integer | Number of lookalikes requested per seed (default `100`). |
| `seeds` | array | Seed companies, each with `seed_slug`, `seed_name`, `seed_domain`, `description`, and `category`. Optional fields: `short_description`, `anchor`, `capabilities`, and `query`. |
| `seed_vendors` | object | Result cells per `(seed, tool)`, populated by the runner. |
| `leaderboard` | array | Aggregated board rows per tool, rebuilt after each run. |

Per-cell details are written to `data/lookalike-runs/<dataset>/<seed>/<tool>.json`, with sanitized request and judge logs in `<tool>.raw.json` beside it.

Judge verdicts are cached in `data/judge-cache/verdicts.jsonl` (gitignored), keyed on judge model, prompt version, seed, a hash of the system prompt, and candidate, so reruns and rejudges reuse them. Delete the file, or set `LOOKALIKE_JUDGE_NO_CACHE=1`, to judge again from scratch.
