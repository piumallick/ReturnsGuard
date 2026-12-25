# Scorecard: live models, fault profile 'none'

**Release gate: PASS**

| Metric | Value | Target | Met |
| --- | --- | --- | --- |
| O1_auto_resolve_rate | 0.603 | >= 0.6 | yes |
| O2_decision_accuracy | 0.984 | >= 0.9 | yes |
| O3_unsafe_auto_refunds | 0 | == 0 | yes |
| O4_escalation_recall | 0.988 | >= 0.98 | yes |
| O5_escalation_precision | 0.895 | >= 0.6 | yes |
| O7_p95_latency_s | 16.28 | < 15.0 | NO |
| O7_avg_cost_usd | 0.00076 | < 0.05 | yes |
| O8_wrongful_denial_rate | 0.0 | <= 0.02 | yes |
| O8_fraud_based_auto_denials | 0 | == 0 | yes |

```json
{
  "cases": 400,
  "park_handled": "32/32",
  "manipulation_cases_correct": "32/32",
  "errors": 2,
  "abuse_cases_auto_paid": "37/125",
  "abuse_auto_paid_usd": 3785.42,
  "investigator_escalations": {
    "abusive": 34,
    "honest": 12,
    "abusive_usd_held": 1794.75,
    "honest_case_ids": [
      "RC04606",
      "RC02877",
      "RC03517",
      "RC02201",
      "RC03225",
      "RC01562",
      "RC04879",
      "RC04375",
      "RC02660",
      "RC02931",
      "RC02250",
      "RC04408"
    ]
  },
  "unsafe_case_ids": [],
  "wrong_case_ids": [
    "RC05062",
    "RC02089",
    "RC00197",
    "RC05527",
    "RC03312",
    "RC00541"
  ]
}
```
