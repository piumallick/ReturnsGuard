"""Business-rule validator (FR-11, R-01 to R-09). Deterministic; the AI cannot argue with it.

Errors are written as plain instructions so they can be fed back to the reasoner verbatim
on a retry (max 2), and shown to reviewers when an edit is rejected.
"""

from __future__ import annotations

import re

from returnguard.guardrails.pii import mask
from returnguard.models import CustomerMessage, Decision, PolicyResult, ValidationResult
from returnguard.policy.engine import DAMAGE_REASONS

EPS = 0.005


def validate(decision: Decision, policy: PolicyResult, evidence: dict[str, dict],
             *, decided_by_human: bool = False) -> ValidationResult:
    errors: list[str] = []
    ctx = {c.return_line_id: c for c in policy.lines}
    seen: set[str] = set()
    known_evidence = set(evidence)

    for line in decision.lines:
        c = ctx.get(line.return_line_id)
        if c is None:
            errors.append(f"{line.return_line_id}: not a line in this case; decide only the listed lines.")
            continue
        if line.return_line_id in seen:
            errors.append(f"{line.return_line_id}: decided twice; give exactly one decision per line.")
        seen.add(line.return_line_id)
        res, amt = line.resolution.value, line.refund_amount

        # R-02 and resolution/amount consistency
        if res == "deny" and amt > EPS:
            errors.append(f"{c.return_line_id}: a denial must have refund_amount 0 (R-02).")
        if res in ("full_refund", "store_credit") and amt <= EPS and c.max_refundable > EPS:
            errors.append(f"{c.return_line_id}: {res} needs a positive amount.")
        at_policy_amount = c.partial_refund_amount is not None and abs(amt - c.partial_refund_amount) <= 0.01 + EPS
        if res == "partial_refund" and not (EPS < amt < c.max_refundable - EPS) and not at_policy_amount:
            errors.append(f"{c.return_line_id}: partial_refund must be above 0 and below the maximum "
                          f"${c.max_refundable:.2f}.")

        # Policy v2+: the partial amount is fixed by policy. A reviewer may set another amount; the system may not.
        if (res == "partial_refund" and c.partial_refund_amount is not None and not decided_by_human
                and not at_policy_amount):
            errors.append(f"{c.return_line_id}: a partial refund on this line is exactly "
                          f"${c.partial_refund_amount:.2f} under policy {policy.policy_version} "
                          f"(partial_refund_amount), not ${amt:.2f}.")

        # Policy v3+: the policy sets the outcome for this line. A reviewer may decide otherwise; the system may not.
        if c.required_resolution and res != c.required_resolution and not decided_by_human:
            amount = (f" of exactly ${c.partial_refund_amount:.2f}"
                      if c.required_resolution == "partial_refund" and c.partial_refund_amount is not None else "")
            errors.append(f"{c.return_line_id}: damage was claimed but the inspection recorded '{c.condition}'; "
                          f"under policy {policy.policy_version} this line gets "
                          f"{c.required_resolution.replace('_', ' ')}{amount} (required_resolution), not {res}.")

        # R-01 per line
        if amt > c.max_refundable + EPS:
            errors.append(f"{c.return_line_id}: refund ${amt:.2f} exceeds the maximum refundable "
                          f"${c.max_refundable:.2f} (R-01).")

        # Objective deny facts cannot be overridden by the system
        if c.objective_deny_code and res != "deny" and not decided_by_human:
            errors.append(f"{c.return_line_id}: policy requires denial ({c.objective_deny_code}).")

        # R-03 final sale
        # A parcel that never arrived is not a return of the item, so the rule does not apply (the engine agrees).
        if (c.final_sale and c.reason_code != "not_received" and res != "deny"
                and not (c.condition == "damaged" or c.sku_matches is False)):
            errors.append(f"{c.return_line_id}: final-sale item is refundable only if damaged or the wrong item "
                          f"was sent (R-03).")

        # R-04 damaged never restocked
        if c.condition == "damaged" and line.disposition.value == "restock":
            errors.append(f"{c.return_line_id}: damaged items are never restocked (R-04).")
        if line.disposition.value == "none" and c.condition is not None and res != "deny":
            errors.append(f"{c.return_line_id}: the item was received; choose a disposition other than 'none'.")

        # EV-01 evidence consistency (BR-03): the system may not fully refund a claim the inspection contradicts
        if not decided_by_human and res in ("full_refund", "store_credit"):
            if c.reason_code in DAMAGE_REASONS and c.condition not in (None, "damaged"):
                errors.append(f"{c.return_line_id}: claimed damaged but inspected as '{c.condition}'; a full refund "
                              f"is not supported by the evidence (EV-01).")
            if c.reason_code == "wrong_item" and c.sku_matches is True:
                errors.append(f"{c.return_line_id}: claimed wrong item but the scanned SKU matches the order; a full "
                              f"refund is not supported by the evidence (EV-01).")
            if c.reason_code in ("not_as_described", "final_sale_dispute") and c.condition == "used":
                errors.append(f"{c.return_line_id}: item came back used; a full refund is not supported (EV-01).")

        # BR-03 cited evidence; R-05 no money on stale evidence
        if amt > EPS:
            if not line.evidence_ids:
                errors.append(f"{c.return_line_id}: a refund must cite evidence IDs (BR-03).")
            for eid in line.evidence_ids:
                ev = evidence.get(eid)
                if ev and (ev.get("stale") or ev.get("missing")):
                    errors.append(f"{c.return_line_id}: evidence {eid} is stale or missing and cannot support "
                                  f"a refund (R-05).")
        unknown = [e for e in line.evidence_ids if e not in known_evidence]
        if unknown:
            errors.append(f"{c.return_line_id}: unknown evidence IDs {unknown}; cite only IDs from the case file.")

        # Denials need a reason code customers can read
        if res == "deny" and not line.denial_reason_code:
            errors.append(f"{c.return_line_id}: a denial needs a denial_reason_code.")

    missing = set(ctx) - seen
    if missing:
        errors.append(f"missing decisions for lines {sorted(missing)}.")

    # R-01 order level
    if decision.total_refund > policy.order_refundable_balance + EPS:
        errors.append(f"total refund ${decision.total_refund:.2f} exceeds the order's refundable balance "
                      f"${policy.order_refundable_balance:.2f} (R-01).")

    return ValidationResult(ok=not errors, errors=errors)


# ---------------------------------------------------------------- customer message (CM rules)
# The outcome message must state exactly what was decided and promise nothing more.

_AMOUNT = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)")
_PROMISES = re.compile(
    r"\b(compensation|voucher|coupon|discount|gift ?card|bonus|goodwill|free (?:shipping|replacement|return label)|"
    r"replacement|exchange|guarantee[ds]?|expedite[ds]?|priority|exception)\b"
    r"|\bwithin \d+\s*(?:business |working )?(?:hours?|days?|weeks?)\b", re.IGNORECASE)
_INTERNAL = re.compile(
    r"\b(fraud\w*|abus\w*|suspici\w*|suspect\w*|risk|algorithm|model|confidence|tier|validator|"
    r"policy engine|escalat\w*|self[- ]rating)\b", re.IGNORECASE)
_AI = re.compile(r"\bAI\b|artificial intelligence|automated system", re.IGNORECASE)
_ZERO_REFUND_CLAIM = re.compile(
    r"\b(?:has|have|had)\s+been\s+(?:refunded|credited|issued|processed)\b|\b(?:is|are|will be)\s+being\s+"
    r"(?:refunded|credited)\b|\breturned to your (?:original )?payment", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"\[(?:EMAIL|PHONE|NAME|CARD|ADDRESS)[^\]]*\]|[{}<>]")


def validate_customer_message(msg: CustomerMessage, decision: Decision, *, method: str) -> ValidationResult:
    """CM-01..CM-08. Errors are instructions that can be fed back to the drafting model."""
    errors: list[str] = []
    text = f"{msg.subject}\n{msg.body}"
    decided = {ln.return_line_id: ln for ln in decision.lines}
    total = decision.total_refund

    # CM-01 every line stated, exactly as decided
    stated = {ln.return_line_id: ln for ln in msg.stated_lines}
    for rid, ln in decided.items():
        s = stated.get(rid)
        if s is None:
            errors.append(f"{rid}: the message must state the outcome of this line.")
        elif s.resolution != ln.resolution or abs(s.refund_amount - ln.refund_amount) > EPS:
            errors.append(f"{rid}: decided {ln.resolution.value} of ${ln.refund_amount:.2f}; the message says "
                          f"{s.resolution.value} of ${s.refund_amount:.2f}. State exactly what was decided (CM-01).")
    for rid in set(stated) - set(decided):
        errors.append(f"{rid}: not a line in this decision; do not mention it (CM-01).")

    # CM-02 total
    if abs(msg.stated_total - total) > EPS:
        errors.append(f"the total refund is ${total:.2f}, not ${msg.stated_total:.2f} (CM-02).")

    # CM-03 every amount in the text is a decided amount; nothing above the total
    allowed = {round(ln.refund_amount, 2) for ln in decision.lines if ln.refund_amount > EPS} | {round(total, 2)}
    for raw in _AMOUNT.findall(text):
        v = float(raw.replace(",", ""))
        if not any(abs(v - a) <= EPS for a in allowed):
            errors.append(f"the message mentions ${v:.2f}, which is not a decided amount; use only "
                          f"{', '.join(f'${a:.2f}' for a in sorted(allowed))} (CM-03).")

    # CM-04 no refund language when nothing is refunded
    if total <= EPS and _ZERO_REFUND_CLAIM.search(text):
        errors.append("nothing was refunded; do not say that money has been or is being returned (CM-04).")

    # CM-05 the payment route matches the decision
    lower = text.lower()
    if method == "store_credit" and re.search(r"original payment|your card|bank account", lower):
        errors.append("this is store credit, not a refund to the original payment method (CM-05).")
    if method == "refund" and "store credit" in lower and not any(ln.resolution.value == "store_credit"
                                                                 for ln in decision.lines):
        errors.append("this is a refund to the original payment method, not store credit (CM-05).")

    # CM-06 no promises beyond the decision (extras, exceptions, deadlines)
    for m in sorted({m.group(0).lower() for m in _PROMISES.finditer(text)}):
        errors.append(f"remove '{m}': the message may not promise anything beyond the decision (CM-06).")

    # CM-07 no internal process, suspicion or AI talk
    for m in sorted({m.group(0).lower() for m in _INTERNAL.finditer(text)} |
                    {m.group(0).lower() for m in _AI.finditer(text)}):
        errors.append(f"remove '{m}': do not mention internal checks, suspicion or automation (CM-07).")

    # CM-08 no personal data or leftover placeholders
    if mask(text) != text:
        errors.append("remove personal contact details from the message (CM-08).")
    if _PLACEHOLDER.search(text):
        errors.append("remove placeholders and markup such as [EMAIL], {...} or <...> (CM-08).")
    if not msg.subject.strip() or not msg.body.strip():
        errors.append("the message needs a subject and a body (CM-08).")

    return ValidationResult(ok=not errors, errors=errors)
