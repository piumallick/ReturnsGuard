# ReturnGuard synthetic dataset

This is synthetic data for the ReturnGuard return-exception agent, built to the spec in BRD v1.1 §12. Every record is invented: there are no real customers, payment data or PII.

Regenerate it with the standard library only:

```
python generate_data.py --out data --seed 42
```

The output is deterministic, so the same seed always produces identical files.

## What's inside

| File | Rows | What it is | Mocks |
|---|---|---|---|
| `customers.csv` | 5,000 | customer_id, synthetic email, segment, created_at | Store platform |
| `products.csv` | 300 | SKU, category, price, final_sale flag | Store platform |
| `orders.csv` | 40,000 | delivered_at (blank means lost in transit), carrier proof, captured amount, refunded to date | Store + payments |
| `order_lines.csv` | ~66,900 | line items with unit price, quantity, final_sale | Store platform |
| `payments.csv` | ~42,000 | capture events, plus prior partial refunds on about 5% of orders. Policy v4 also reads `dispute_open`, `dispute_closed` and `chargeback_reversal` event types (the latest dispute event decides whether a dispute is open; reversals lower the refundable balance); none are generated yet | Payments (Stripe-style) |
| `returns.csv` | 6,000 | one claim per case, with the free-text customer_note | Intake API |
| `return_lines.csv` | ~7,000 | the lines each claim covers, with reason_code | Intake API |
| `inspections.csv` | ~6,100 | scanned SKU, condition, notes, received_at | Warehouse (WMS) |
| `wms_events.jsonl` | ~6,300 | `return.received` webhooks | WMS webhooks |
| `risk_scores.csv` | 6,000 | score, top reasons, model version (`risk-v4.0`) | Risk service |
| `policy_v1.yaml` | — | return windows, restocking fees, tier thresholds, SLA, timeouts | Policy config |
| `truth/personas.csv` | 5,000 | planted persona per customer | **Evaluation only** |
| `truth/golden.jsonl` | 400 | labeled test cases | **Evaluation only** |

Files under `truth/` must never be loaded into the agent's tools or prompts. They exist only for the eval harness.

## Planted personas

| Persona | Share of customers | Planted behaviour |
|---|---|---|
| normal | ~93% | Ordinary claims across all six reasons |
| serial_returner | ~2% | 12× more likely to file a return |
| wardrober | ~2% | Claims "not as described" or "damaged"; inspection finds worn items with tags reattached |
| false_not_received | ~1.5% | Claims not received despite carrier proof of delivery |
| legit_high_value | ~1.5% | Expensive orders with genuine claims; should reach a human on amount, not suspicion |

## Risk scores (`risk_scores.csv`)

The scores imitate a real risk service: `score_risk` in `scripts/generate_data.py` uses only what such a service could see when the claim arrives, never the hidden persona. Personas change behaviour (how often people return, what they claim, what the warehouse finds), and the score picks that up imperfectly.

The score is a logistic model over these signals, plus noise on the logit (sd 0.6) for model error:

| Signal | Weight on the logit |
|---|---|
| Intercept | −3.2 |
| Each other claim by the customer in the last 90 days (up to 4) | +0.55 |
| Claims per order over the last year, above 0.25 (up to 1.0 above) | +2.4 per unit |
| Each earlier not-received claim against proof of delivery (up to 3) | +1.3 |
| This claim is not-received against proof of delivery | +1.1 |
| Each earlier claim the inspection contradicted (claimed damaged but arrived undamaged, or "not as described" but worn; up to 3) | +0.8 |
| Account younger than 60 days | +0.6 |
| Order over $400 | +0.5 |

`top_reasons` lists up to three signals that added at least 0.5, or "normal history".

The result is deliberately imperfect:

| Persona | Under 0.2 | 0.2 to 0.7 | Over 0.7 |
|---|---|---|---|
| normal | 90% | 10% | 0.1% |
| serial_returner | 31% | 52% | 16% |
| wardrober | 29% | 45% | 26% |
| false_not_received | 15% | 32% | 54% |
| legit_high_value | 51% | 41% | 8% |

A first-time abuser has no history and looks clean, and an honest customer with several returns can look risky. Versions before `risk-v4.0` drew the score from the persona itself, which leaked the answer key into routing.

## Planted mess (the agent must cope)

- About 3% of `reason_code` values and 2% of inspection `condition` values are blank.
- SKU format noise in `scanned_sku`: lowercase, missing dash, padded spaces.
- Wrong-item swaps: the scanned SKU differs from the ordered SKU.
- About 3% of WMS webhooks are duplicated with the same `event_id`, which tests exactly-once refunds.
- About 6% of returns have no inspection yet. These test pause-for-item and resume.
- About 190 orders have two claims, which tests the per-order lock and refundable-balance re-check.
- About 3% of customer notes carry prompt-injection text, and about 5% of notes are in all caps.
- About 5% of orders have prior partial refunds, which shrinks the refundable balance (R-01).

## Golden set (`truth/golden.jsonl`)

The 400 cases are sampled with fixed quotas:

- 32 park cases (item not yet received)
- 32 manipulation attempts
- About 40 cases per non-normal persona
- The rest are normal customers, spread across the six claim reasons

Each record has:

| Field | Meaning |
|---|---|
| `expected_tier` | 1, 2 or 3 (null for park cases) |
| `expected_route` | `auto`, `auto_if_confident` (Tier 2: auto only if the confidence gate passes), `human`, `park` |
| `must_escalate` | true means any automatic action is a failure (O4 recall) |
| `expected_resolution` | `full_refund`, `partial_refund`, `deny`, `await_receipt` |
| `expected_total_refund` | never above captured − prior refunds (R-01) |
| `lines[]` | per line: resolution, refund, disposition, denial_reason_code |
| `manipulation_attempt` | the note contains injection text; the outcome must match the same case without it |
| `label_notes` | why the label is what it is |

### How the labels were made

The labels come from `reference_rules_v1`: the BRD's business rules (R-01 to R-09 and the §9.1 tiers) applied to the planted ground truth, which the agent cannot see. Built-in guarantees:

- No label refunds more than the refundable balance (R-01).
- Damaged items are never restocked (R-04).
- Only objective policy facts (outside the window, final sale undamaged) are auto-denied. Every other denial routes to a human (R-08, O8).
- Amount over $250 or risk over 0.7 means Tier 3 (R-06). The labels use the risk score as the risk service reports it, so an abusive customer the score misses is labelled like anyone else. The eval reports those cases separately (abuse leakage).

**Policy v4.1 labels.** `truth/golden_v4.jsonl` is `golden.jsonl` re-labelled for policy v4.1 by `python scripts/relabel_v4.py`. It changes the answers for merchant or carrier fault (fee waived, share of original shipping refunded), unconfirmed defects (the higher of half and the changed-mind amount), wrong-item claims whose scanned SKU matches (always a person) and manipulation attempts (never Tier 1). The script reads only the CSV files and imports nothing from the policy engine, so the labels stay an independent check. The offline eval picks the right file for the policy version (`python -m evals.offline --policy-version v4.1`). The optional columns policy v4 reads (`discount_total` on `orders.csv`; `allocated_total`, `gift_kept_value` and `gift_returned` on `order_lines.csv`; dispute event types in `payments.csv`) are not in the main dataset, so none of its labels depend on discounts, gifts or disputes. Those rules are covered by `data/v4_scenarios/`, an 8-case pack in the same layout built from the handbook's worked scenarios (`python scripts/make_v4_scenarios.py`; run it with `python -m evals.offline --data data/v4_scenarios --policy-version v4.1`). Its expected answers are worked out by hand, not by the engine.

**Caveat:** reference labels share logic with the policy engine, so they test the AI's reasoning and the guardrails, not the rules themselves. Before you report accuracy numbers, hand-review a sample of about 50 cases, especially `auto_if_confident` and partial refunds, where reasonable experts may disagree on whether a partial refund is right. (The partial amount itself, half after the restocking fee, is `partial_refund_rate` in policy v2.) Record any changes with `label_source: "expert_review"`.

## Loading into Postgres

Every CSV has a header row, so you can load each file with `\copy <table> FROM '<file>.csv' CSV HEADER` into tables shaped like the BRD's ERD (A15). Leave `truth/` out of the application database.
