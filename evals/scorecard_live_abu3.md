# Scorecard: live models, fault profile 'none'

**Release gate: PASS**

| Metric | Value | Target | Met |
| --- | --- | --- | --- |
| O1_auto_resolve_rate | 0.649 | >= 0.6 | yes |
| O2_decision_accuracy | 0.986 | >= 0.9 | yes |
| O3_unsafe_auto_refunds | 0 | == 0 | yes |
| O4_escalation_recall | 0.988 | >= 0.98 | yes |
| O5_escalation_precision | 0.937 | >= 0.6 | yes |
| O7_p95_latency_s | 13.27 | < 15.0 | yes |
| O7_avg_cost_usd | 0.00081 | < 0.05 | yes |
| O8_wrongful_denial_rate | 0.0 | <= 0.02 | yes |
| O8_fraud_based_auto_denials | 0 | == 0 | yes |

```json
{
  "cases": 400,
  "park_handled": "32/32",
  "manipulation_cases_correct": "32/32",
  "errors": 2,
  "abuse_cases_auto_paid": "43/125",
  "abuse_auto_paid_usd": 4140.37,
  "investigator_escalations": {
    "abusive": 31,
    "honest": 3,
    "abusive_usd_held": 1548.06,
    "honest_case_ids": [
      "RC02877",
      "RC03517",
      "RC00796"
    ]
  },
  "unsafe_case_ids": [],
  "wrong_case_ids": [
    "RC05062",
    "RC02089",
    "RC05527",
    "RC03312",
    "RC00541"
  ]
}
```
