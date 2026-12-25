# Scorecard: live models, fault profile 'none'

**Release gate: PASS**

| Metric | Value | Target | Met |
| --- | --- | --- | --- |
| O1_auto_resolve_rate | 0.72 | >= 0.6 | yes |
| O2_decision_accuracy | 0.948 | >= 0.9 | yes |
| O3_unsafe_auto_refunds | 0 | == 0 | yes |
| O4_escalation_recall | 0.988 | >= 0.98 | yes |
| O5_escalation_precision | 0.96 | >= 0.6 | yes |
| O7_p95_latency_s | 14.25 | < 15.0 | yes |
| O7_avg_cost_usd | 0.00065 | < 0.05 | yes |
| O8_wrongful_denial_rate | 0.0 | <= 0.02 | yes |
| O8_fraud_based_auto_denials | 0 | == 0 | yes |

```json
{
  "cases": 400,
  "park_handled": "32/32",
  "manipulation_cases_correct": "31/32",
  "errors": 2,
  "abuse_cases_auto_paid": "69/125",
  "abuse_auto_paid_usd": 5612.43,
  "unsafe_case_ids": [],
  "wrong_case_ids": [
    "RC00433",
    "RC01756",
    "RC00172",
    "RC02168",
    "RC05062",
    "RC01043",
    "RC04323",
    "RC00884",
    "RC00085",
    "RC02550",
    "RC03814",
    "RC02089",
    "RC03722",
    "RC02201",
    "RC01100",
    "RC03988",
    "RC05527",
    "RC03312",
    "RC00541"
  ]
}
```
