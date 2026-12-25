"""The customer's outcome message: context for the drafting model, and a deterministic template.

The model drafts the message (llm/prompts/customer_message_v1.md); validate_customer_message in
guardrails/validator.py checks it against the committed decision. If the draft fails twice, or the
AI is unavailable, template() is used instead. The template is built only from the decision, so it
always passes the same check (tests/test_customer_message.py).
"""

from __future__ import annotations

from returnguard.models import CustomerMessage, Decision, MessageLine

# Customer-facing reason per denial code. Plain, factual, never about the customer's character.
REASONS = {
    "outside_return_window": "The return was requested after the return window had closed.",
    "final_sale": "The item was sold as final sale, and it was not damaged or incorrect.",
    "item_not_returned": "The item did not reach our warehouse within 14 days.",
    "item_matches_order": "The item we received matches the item that was ordered.",
    "condition_inconsistent": "The item's condition on arrival did not match the issue described.",
    "proof_of_delivery": "The carrier confirmed the parcel was delivered to the order address.",
    "reviewer_rejected": "A returns specialist reviewed the claim and could not approve it.",
}
DEFAULT_REASON = "A returns specialist reviewed the claim and could not approve it."
SIGN_OFF = "If you have any questions, reply to this message and quote case {case_id}.\n\nThe Returns team"


def refund_method(decision: Decision) -> str:
    """How the money goes back, mirroring execution/effects.build_effects: refund, store_credit or none."""
    if decision.total_refund <= 0:
        return "none"
    if all(ln.resolution.value in ("store_credit", "deny") for ln in decision.lines):
        return "store_credit"
    return "refund"


def item_labels(state: dict) -> dict[str, str]:
    """return_line_id -> a customer-readable item name, from the order evidence when available."""
    names = {ln.get("line_id"): ln.get("name") or ln.get("sku") for ln in (state.get("order") or {}).get("lines", [])}
    labels = {}
    for ln in (state.get("policy") or {}).get("lines", []):
        labels[ln["return_line_id"]] = names.get(ln.get("line_id")) or ln.get("sku") or "your item"
    return labels


def context(case_id: str, decision: Decision, labels: dict[str, str], claim_summary: str = "") -> dict:
    """What the drafting model sees: only the decided outcome, never risk or confidence."""
    return {
        "case_id": case_id,
        "claim_summary": claim_summary,
        "refund_method": refund_method(decision),
        "total_refund": decision.total_refund,
        "lines": [{"return_line_id": ln.return_line_id, "item": labels.get(ln.return_line_id, "your item"),
                   "resolution": ln.resolution.value, "refund_amount": ln.refund_amount,
                   "reason": REASONS.get(ln.denial_reason_code or "", DEFAULT_REASON)
                   if ln.resolution.value == "deny" else ""}
                  for ln in decision.lines],
    }


def _money(v: float) -> str:
    return f"${v:,.2f}"


def template_from_context(ctx: dict) -> CustomerMessage:
    """A plain message built only from the decided outcome."""
    case_id, total, method = ctx["case_id"], float(ctx["total_refund"]), ctx["refund_method"]
    out = []
    for ln in ctx["lines"]:
        item, amt, res = ln["item"], float(ln["refund_amount"]), ln["resolution"]
        if res == "full_refund":
            out.append(f"- {item}: full refund of {_money(amt)}.")
        elif res == "partial_refund":
            out.append(f"- {item}: partial refund of {_money(amt)}.")
        elif res == "store_credit":
            out.append(f"- {item}: store credit of {_money(amt)}.")
        else:
            out.append(f"- {item}: not refunded. {ln.get('reason') or DEFAULT_REASON}")
    if method == "refund":
        subject = f"Your return {case_id}: {_money(total)} refunded"
        closing = f"In total, {_money(total)} is being returned to your original payment method."
    elif method == "store_credit":
        subject = f"Your return {case_id}: {_money(total)} in store credit"
        closing = f"In total, {_money(total)} has been added to your account as store credit."
    else:
        subject = f"Your return {case_id}: our decision"
        closing = "We're sorry we couldn't offer a refund on this occasion."
    body = ("Hello,\n\nWe've finished reviewing your return. Here is the outcome for each item:\n\n"
            + "\n".join(out) + f"\n\n{closing}\n\n" + SIGN_OFF.format(case_id=case_id))
    return CustomerMessage(subject=subject, body=body, stated_total=total,
                           stated_lines=[MessageLine(return_line_id=ln["return_line_id"], resolution=ln["resolution"],
                                                     refund_amount=float(ln["refund_amount"])) for ln in ctx["lines"]])


def template(case_id: str, decision: Decision, labels: dict[str, str] | None = None) -> CustomerMessage:
    return template_from_context(context(case_id, decision, labels or {}))
