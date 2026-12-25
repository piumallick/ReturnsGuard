# Evals

| File | What it is |
|---|---|
| `run.py` | full-stack eval: the 400-case golden set through a running stack |
| `offline.py` | the same set with the fake reasoner, no model calls (runs in CI) |
| `policy_rag.py`, `policy_questions.jsonl`, `policy_rag_results.json` | retrieval and answer eval for the policy assistant |
| `judge.py`, `judge_abu3.md` | grades the explanations written for reviewers |
| `calibrate.py`, `calibration.md` | calibrates the confidence weights |
| `metrics.py` | the metric definitions and the release gate |

## Live run results

Each live run leaves two files named after its `--out`:

- `scorecard_live_<name>.md`: the readable scorecard, with the gate result and the wrong case ids.
- `scorecard_live_<name>.records.jsonl`: one record per case (reference label, decision, route, confidence, cost).

Both are committed. **The records are inputs, not only logs.** The MCP tool `eval_results` and `scripts/review_memory.py` read `scorecard_live_<name>.records.jsonl`, and the confidence weights in `guardrails/confidence_weights.json` were calibrated from `scorecard_live` and `scorecard_live_risk4`. Do not delete or rename a records file without checking those.

Other scorecards (`scorecard.md`, `scorecard_offline*.md`, `scorecard_stack.md`, `scorecard_chaos.md`) are local or CI output and are not committed; CI uploads them as artifacts.

## Running a live eval

Use the `returnsguard-live-eval` skill. Pick a new `--prefix` each time. A live run costs about $0.30 to $0.35. Each run is scored against the labels for the policy version it ran on (`data/truth/golden.jsonl` for v3, `golden_v4.jsonl` for v4.1). Compare two runs only when the policy version, prompts and golden file match.
