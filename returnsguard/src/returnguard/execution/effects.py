"""Pure helpers: deterministic IDs and the ordered list of side effects for a decision.

Effects run in a fixed order with the irreversible money step last among the system changes:
  1. set_disposition (WMS)   2. close_return (store)   3. refund or store_credit (payments/store)
  4. notify_customer: the validated outcome message, sent only once everything above is done
"""

from __future__ import annotations

import hashlib
import json

from returnguard.models import Decision


def stable_hash(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:24]


def decision_id(case_id: str, decided_by: str, decision: Decision) -> str:
    """Same case + same decider + same content -> same ID, so a re-run node cannot create a second decision."""
    return f"D-{stable_hash(case_id, decided_by, decision.model_dump(mode='json'))}"


def idempotency_key(case_id: str, decision_id_: str, effect_type: str, scope: str) -> str:
    return f"rg-{stable_hash(case_id, decision_id_, effect_type, scope)}"


def build_effects(case_id: str, order_id: str, decision_id_: str, decision: Decision,
                  received_lines: set[str], customer_message: dict | None = None,
                  customer_id: str | None = None) -> list[dict]:
    rows: list[dict] = []
    for line in decision.lines:
        if line.return_line_id in received_lines and line.disposition.value != "none":
            rows.append({"step_no": 1, "effect_type": "set_disposition", "scope": line.return_line_id,
                             "payload": {"case_id": case_id, "return_line_id": line.return_line_id,
                                      "disposition": line.disposition.value}})
    codes = sorted({ln.denial_reason_code for ln in decision.lines if ln.denial_reason_code})
    rows.append({"step_no": 2, "effect_type": "close_return", "scope": "case",
                     "payload": {"case_id": case_id, "order_id": order_id,
                              "resolution": decision.overall_resolution, "reason_codes": codes}})
    total = decision.total_refund
    if total > 0:
        credit_only = all(ln.resolution.value in ("store_credit", "deny") for ln in decision.lines)
        effect = "store_credit" if credit_only else "refund"
        rows.append({"step_no": 3, "effect_type": effect, "scope": "case",
                         "payload": {"case_id": case_id, "order_id": order_id, "amount": total}})
    if customer_message:
        rows.append({"step_no": 4, "effect_type": "notify_customer", "scope": "case",
                         "payload": {"case_id": case_id, "order_id": order_id, "customer_id": customer_id,
                                  **customer_message}})
    for r in rows:
        r["idempotency_key"] = idempotency_key(case_id, decision_id_, r["effect_type"], r["scope"])
    return rows


COMPENSATION = {"set_disposition": "reset_disposition", "close_return": "reopen_return"}
