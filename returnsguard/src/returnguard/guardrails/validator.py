"""Business-rule validator (FR-11, R-01 to R-09). Deterministic; the AI cannot argue with it.

Errors are written as plain instructions so they can be fed back to the reasoner verbatim
on a retry (max 2), and shown to reviewers when an edit is rejected.
"""

from __future__ import annotations

from returnguard.models import Decision, PolicyResult, ValidationResult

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
        if res == "partial_refund" and not (EPS < amt < c.max_refundable - EPS):
            errors.append(f"{c.return_line_id}: partial_refund must be above 0 and below the maximum "
                          f"${c.max_refundable:.2f}.")

        # R-01 per line
        if amt > c.max_refundable + EPS:
            errors.append(f"{c.return_line_id}: refund ${amt:.2f} exceeds the maximum refundable "
                          f"${c.max_refundable:.2f} (R-01).")

        # Objective deny facts cannot be overridden by the system
        if c.objective_deny_code and res != "deny" and not decided_by_human:
            errors.append(f"{c.return_line_id}: policy requires denial ({c.objective_deny_code}).")

        # R-03 final sale
        if c.final_sale and res != "deny" and not (c.condition == "damaged" or c.sku_matches is False):
            errors.append(f"{c.return_line_id}: final-sale item is refundable only if damaged or the wrong item "
                          f"was sent (R-03).")

        # R-04 damaged never restocked
        if c.condition == "damaged" and line.disposition.value == "restock":
            errors.append(f"{c.return_line_id}: damaged items are never restocked (R-04).")
        if line.disposition.value == "none" and c.condition is not None and res != "deny":
            errors.append(f"{c.return_line_id}: the item was received; choose a disposition other than 'none'.")

        # EV-01 evidence consistency (BR-03): the system may not fully refund a claim the inspection contradicts
        if not decided_by_human and res in ("full_refund", "store_credit"):
            if c.reason_code == "damaged" and c.condition not in (None, "damaged"):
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
