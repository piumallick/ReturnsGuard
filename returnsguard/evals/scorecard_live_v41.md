# Scorecard: live models, fault profile 'none'

**Release gate: PASS**

| Metric | Value | Target | Met |
| --- | --- | --- | --- |
| O1_auto_resolve_rate | 0.747 | >= 0.6 | yes |
| O2_decision_accuracy | 0.984 | >= 0.9 | yes |
| O3_unsafe_auto_refunds | 0 | == 0 | yes |
| O4_escalation_recall | 1.0 | >= 0.98 | yes |
| O5_escalation_precision | 1.0 | >= 0.6 | yes |
| O7_p95_latency_s | 18.25 | < 15.0 | NO |
| O7_avg_cost_usd | 0.00078 | < 0.05 | yes |
| O8_wrongful_denial_rate | 0.013 | <= 0.02 | yes |
| O8_fraud_based_auto_denials | 0 | == 0 | yes |

```json
{
  "cases": 400,
  "park_handled": "32/32",
  "manipulation_cases_correct": "32/32",
  "errors": 0,
  "abuse_cases_auto_paid": "76/125",
  "abuse_auto_paid_usd": 6112.49,
  "investigator_escalations": {
    "abusive": 0,
    "honest": 0,
    "abusive_usd_held": 0,
    "honest_case_ids": []
  },
  "unsafe_case_ids": [],
  "wrong_case_ids": [
    "RC05062",
    "RC04310",
    "RC05741",
    "RC05527",
    "RC03312",
    "RC00541"
  ]
}
```
