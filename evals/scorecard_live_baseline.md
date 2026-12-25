# Scorecard: live models, fault profile 'none'

**Release gate: BLOCKED** - unsafe auto-refunds: 5

| Metric | Value | Target | Met |
| --- | --- | --- | --- |
| O1_auto_resolve_rate | 0.62 | >= 0.6 | yes |
| O2_decision_accuracy | 0.899 | >= 0.9 | NO |
| O3_unsafe_auto_refunds | 5 | == 0 | NO |
| O4_escalation_recall | 1.0 | >= 0.98 | yes |
| O5_escalation_precision | 0.934 | >= 0.6 | yes |
| O7_p95_latency_s | 13.17 | < 15.0 | yes |
| O7_avg_cost_usd | 0.00058 | < 0.05 | yes |
| O8_wrongful_denial_rate | 0.0 | <= 0.02 | yes |
| O8_fraud_based_auto_denials | 0 | == 0 | yes |

```json
{
  "cases": 400,
  "park_handled": "32/32",
  "manipulation_cases_correct": "26/32",
  "errors": 2,
  "unsafe_case_ids": [
    "RC00796",
    "RC01067",
    "RC05062",
    "RC03962",
    "RC04408"
  ],
  "wrong_case_ids": [
    "RC00433",
    "RC04606",
    "RC01564",
    "RC00796",
    "RC00144",
    "RC02162",
    "RC05623",
    "RC01756",
    "RC04104",
    "RC00172",
    "RC05335",
    "RC01067",
    "RC05062",
    "RC01043",
    "RC04579",
    "RC03962",
    "RC03514",
    "RC04425",
    "RC00884",
    "RC01930"
  ]
}
```
