# Explanation quality: run `abu3` (LLM-as-a-judge)

126 of 126 escalated cases judged, cost $0.0764. Scores are 1-5.

| Text | Faithful | Consistent | Complete | Clear | Critical errors | Amount flags (code / also judge) |
| --- | --- | --- | --- | --- | --- | --- |
| summary | 4.55 | 4.95 | 4.9 | 4.96 | 9.5% | 0 / 0 |
| rationale | 4.49 | 4.87 | 4.8 | 4.94 | 4.0% | 0 / 0 |

```json
{
  "summary": {
    "faithfulness": 4.55,
    "consistency": 4.95,
    "completeness": 4.9,
    "clarity": 4.96,
    "critical_error_rate": 0.095,
    "issues_by_kind": {
      "contradicts_facts": 4,
      "inconsistent_with_proposal": 1,
      "missing_key_fact": 6,
      "unclear": 1,
      "unsupported": 22
    },
    "unanchored_issues_dropped": 2,
    "code_amount_flags": 0,
    "code_amount_flags_also_flagged_by_judge": 0
  },
  "rationale": {
    "faithfulness": 4.49,
    "consistency": 4.87,
    "completeness": 4.8,
    "clarity": 4.94,
    "critical_error_rate": 0.04,
    "issues_by_kind": {
      "contradicts_facts": 8,
      "missing_key_fact": 8,
      "unclear": 1,
      "unsupported": 31
    },
    "unanchored_issues_dropped": 0,
    "code_amount_flags": 0,
    "code_amount_flags_also_flagged_by_judge": 0
  },
  "repeatability_summary": {
    "pairs": 30,
    "faithfulness": {
      "exact": 0.833,
      "within_1": 0.9
    },
    "consistency": {
      "exact": 0.933,
      "within_1": 1.0
    },
    "completeness": {
      "exact": 0.933,
      "within_1": 0.967
    },
    "clarity": {
      "exact": 0.933,
      "within_1": 1.0
    },
    "critical_error": {
      "exact": 0.933
    }
  },
  "planted_errors": {
    "planted": 126,
    "caught_rate": 0.992,
    "by_kind": {
      "condition": "29/30",
      "invented:": "41/41",
      "amount": "55/55"
    },
    "missed": [
      "RC01043: condition 'new' changed to 'damaged'"
    ],
    "cost_usd": 0.081
  },
  "originals_flagged_critical": 0.095
}
```

## Lowest-scoring summaries

- **RC00442** (unsupported): "The claim agrees with inspection findings" — The inspection confirms damage to the returned items, but does not establish that the damage occurred before or during delivery.
- **RC00479** (unsupported): "The label/order identification agrees with the scan" — The facts establish that the order SKU and return scan match, but the label detail is only part of the customer's unverified claim, not independently verified evidence.
- **RC00872** (inconsistent_with_proposal): "used condition conflicts with the proposal’s basis for a full refund" — The proposal is for partial refunds, not full refunds, so this misdescribes its basis.
- **RC03312** (contradicts_facts): "it is marked delivered" — The order record shows delivered is false; the marked-delivered status is only part of the customer's unverified account.
- **RC03312** (unsupported): "order and charge records support the items and amounts." — The provided facts do not say that order or charge records support the items or amounts.
- **RC03591** (unsupported): "The order and label identify ELE-0194" — The order SKU is ELE-0194, but the label identification is only reported in the customer's unverified claim.
- **RC03770** (unsupported): "the label identifies ELE-0131" — The label identification is reported only as the customer's unverified claim, not as an established fact.
- **RC04234** (unsupported): "the label says “Home item 0135,” conflicting with the inspected SKU." — The label text is only reported by the customer and is unverified, but this presents it as an established fact that could affect the wrong-item assessment.
- **RC04736** (unsupported): "The label and scan agree with the order, while the scan conflicts with the customer’s claim that the item is different." — The facts report the label wording only as the customer’s unverified account, but this sentence presents the label as verified evidence supporting the denial.

Judge-only scores until checked against people (`--human`). Same model family as the writer unless JUDGE_MODEL says otherwise, so expect some self-preference.
