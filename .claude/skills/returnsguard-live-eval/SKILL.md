---
name: returnsguard-live-eval
description: Use to run the ReturnsGuard full-stack eval (400-case golden set) with live models, or to read and explain a scorecard. Covers the isolated stack, the command, cost, and how to read wrong cases without being misled.
---

# Live full-stack eval

It sends the 400 golden claims through the real stack with live models and scores each decision against the reference labels for the active policy. It costs about $0.30-0.35 and takes about 10-15 minutes. It calls external model APIs, so do not start it without the user's request.

## Before you run
1. Start the isolated review stack with the `returnsguard-review-stack` skill. The eval must not touch the user's own database or ports.
2. The stack must run on the code being tested. If you changed code or prompts after it started, restart it.
3. Check `.env` has `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` set. Never print their values.

## Run
Pick a new `--prefix` each time (for example `v41fix`). Eval cases are stored as `<prefix>__RC00541` and are hidden from the UI and API lists.

```bash
set -a; . ./.env; set +a
export DATABASE_URL=postgresql://returnguard:returnguard@localhost:5432/returnguard_review \
       REDIS_URL=redis://localhost:6379/5 MOCKS_BASE_URL=http://localhost:8101 \
       SHADOW_MODE=false LLM_MODE=live POLICY_VERSION=v4.1 PYTHONPATH=src
python -m evals.run --api http://localhost:8001 --prefix <new-prefix> --concurrency 6 \
       --out evals/scorecard_live_<name>.md
```
It prints "scoring against golden_v4.jsonl" once started. Watch progress with a count of statuses for `case_id LIKE '<prefix>\_\_%'` in `return_case`. Run it in the background and do not poll in a tight loop.

`--fault chaos` needs the mocks started with `FAULT_PROFILE=chaos` and `RETRY_BACKOFF_SCALE=0.05`, as in `make eval-chaos`.

## Read the scorecard
- The release gate is: 0 unsafe auto-refunds and 0 fraud-based auto-denials. Accuracy target is 0.9 or more. p95 latency under 15s has been missed in recent runs; say so rather than skipping it.
- `scorecard_live*.md` and `scorecard_live*.records.jsonl` are committed (see `evals/README.md`: the records are read by the MCP `eval_results` tool and the calibration). Other `scorecard*.md` files are local output and gitignored. Commit a run's pair only when asked.
- For each id in `wrong_case_ids`, open the record (`label` vs `decision`, `route`, `confidence`). Sort the misses into: sent to a person with a different proposal (no money moved), decided automatically (a real problem), or an artifact of the run.
- **Artifact check:** the mock payment service remembers refunds. If a real (unprefixed) case on the same order was resolved earlier, the eval copy sees nothing left to refund and shows $0. Check for that before blaming the model.
- Compare with the previous run only if the policy version, prompts and golden file match; otherwise say what differs.

## Report
Give the table (gate, accuracy, unsafe, wrongful denial, auto-resolve, p95, cost), the wrong cases with causes, and what was not verified. A single live run has variance; do not claim a fix is proven from one case.
