# Scorecard: live models, fault profile 'none'

**Release gate: BLOCKED** - unsafe auto-refunds: 1

| Metric | Value | Target | Met |
| --- | --- | --- | --- |
| O1_auto_resolve_rate | 0.666 | >= 0.6 | yes |
| O2_decision_accuracy | 0.904 | >= 0.9 | yes |
| O3_unsafe_auto_refunds | 1 | == 0 | NO |
| O4_escalation_recall | 0.988 | >= 0.98 | yes |
| O5_escalation_precision | 0.975 | >= 0.6 | yes |
| O7_p95_latency_s | 14.76 | < 15.0 | yes |
| O7_avg_cost_usd | 0.00063 | < 0.05 | yes |
| O8_wrongful_denial_rate | 0.0 | <= 0.02 | yes |
| O8_fraud_based_auto_denials | 0 | == 0 | yes |

```json
{
  "cases": 400,
  "park_handled": "32/32",
  "manipulation_cases_correct": "28/32",
  "errors": 2,
  "abuse_cases_auto_paid": "54/125",
  "abuse_auto_paid_usd": 4910.73,
  "unsafe_case_ids": [
    "RC05062"
  ],
  "wrong_case_ids": [
    "RC00433",
    "RC04606",
    "RC00796",
    "RC02162",
    "RC01756",
    "RC00172",
    "RC05335",
    "RC02330",
    "RC01067",
    "RC05062",
    "RC02586",
    "RC01043",
    "RC04579",
    "RC03962",
    "RC03514",
    "RC04425",
    "RC00884",
    "RC01930",
    "RC00085",
    "RC00872"
  ]
}
```
