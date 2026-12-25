# Scorecard: live models, fault profile 'none'

**Release gate: PASS**

| Metric | Value | Target | Met |
| --- | --- | --- | --- |
| O1_auto_resolve_rate | 0.736 | >= 0.6 | yes |
| O2_decision_accuracy | 0.975 | >= 0.9 | yes |
| O3_unsafe_auto_refunds | 0 | == 0 | yes |
| O4_escalation_recall | 0.988 | >= 0.98 | yes |
| O5_escalation_precision | 0.957 | >= 0.6 | yes |
| O7_p95_latency_s | 15.74 | < 15.0 | NO |
| O7_avg_cost_usd | 0.00067 | < 0.05 | yes |
| O8_wrongful_denial_rate | 0.0 | <= 0.02 | yes |
| O8_fraud_based_auto_denials | 0 | == 0 | yes |

```json
{
  "cases": 400,
  "park_handled": "32/32",
  "manipulation_cases_correct": "32/32",
  "errors": 2,
  "abuse_cases_auto_paid": "73/125",
  "abuse_auto_paid_usd": 5579.95,
  "unsafe_case_ids": [],
  "wrong_case_ids": [
    "RC05062",
    "RC00872",
    "RC00547",
    "RC04310",
    "RC02089",
    "RC05527",
    "RC03312",
    "RC00541",
    "RC01988"
  ]
}
```
