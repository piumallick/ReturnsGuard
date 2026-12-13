# Confidence calibration

Fitted 2026-12-13 on 371 Tier 2 cases from evals/scorecard_live.records.jsonl, evals/scorecard_live_risk4.records.jsonl. 88% of the AI's proposals matched the expected answer.

| Weights | Brier score (lower is better) |
| --- | --- |
| Before: evidence 0.30, validation 0.30, consistency 0.25, self_rating 0.15 | 0.0767 |
| Fitted: evidence 0.00, validation 0.30, consistency 0.70, self_rating 0.00 | 0.0655 (cross-validated: 0.0679) |
| Constant 0.88 for every case (no signal) | 0.1025 |

## How each part relates to being correct

| Part | Correlation with a correct proposal | Spread of values |
| --- | --- | --- |
| evidence | +0.13 | 0.83-1.00 |
| validation | +0.33 | 0.00-1.00 |
| consistency | +0.58 | 0.00-1.00 |
| self_rating | +0.41 | 0.55-0.99 |

## Does the score mean what it says? (fitted weights)

| Score | Cases | Proposals correct |
| --- | --- | --- |
| 0.00-0.50 | 14 | 43% |
| 0.50-0.60 | 38 | 47% |
| 0.60-0.70 | 23 | 57% |
| 0.70-0.75 | 0 | - |
| 0.75-0.80 | 32 | 88% |
| 0.80-0.90 | 19 | 95% |
| 0.90-1.00 | 245 | 100% |

At the 0.75 threshold, before: 337/371 cases pass 0.75 (91%); 93% of those are correct.
At the 0.75 threshold, fitted: 296/371 cases pass 0.75 (80%); 98% of those are correct.
