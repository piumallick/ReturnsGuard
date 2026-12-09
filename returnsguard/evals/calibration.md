# Confidence calibration

Fitted 2026-12-08 on 181 Tier 2 cases from evals/scorecard_live.records.jsonl. 88% of the AI's proposals matched the expected answer.

| Weights | Brier score (lower is better) |
| --- | --- |
| Before: evidence 0.30, validation 0.30, consistency 0.25, self_rating 0.15 | 0.0811 |
| Fitted: evidence 0.05, validation 0.15, consistency 0.65, self_rating 0.15 | 0.0697 (cross-validated: 0.0729) |
| Constant 0.88 for every case (no signal) | 0.1068 |

## How each part relates to being correct

| Part | Correlation with a correct proposal | Spread of values |
| --- | --- | --- |
| evidence | +0.12 | 0.83-1.00 |
| validation | +0.30 | 0.60-1.00 |
| consistency | +0.58 | 0.00-1.00 |
| self_rating | +0.44 | 0.55-0.99 |

## Does the score mean what it says? (fitted weights)

| Score | Cases | Proposals correct |
| --- | --- | --- |
| 0.00-0.50 | 6 | 67% |
| 0.50-0.60 | 21 | 43% |
| 0.60-0.70 | 13 | 46% |
| 0.70-0.75 | 2 | 50% |
| 0.75-0.80 | 8 | 100% |
| 0.80-0.90 | 10 | 100% |
| 0.90-1.00 | 121 | 100% |

At the 0.75 threshold, before: 163/181 cases pass 0.75 (90%); 93% of those are correct.
At the 0.75 threshold, fitted: 139/181 cases pass 0.75 (77%); 100% of those are correct.
