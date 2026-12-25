"""Deterministic policy engine (FR-08). No LLM, no I/O: pure functions over evidence.

It answers, per returned line: is it inside the window, is it final sale, does the
inspection agree with the claim, what is the most we may refund (R-01), what a partial
refund pays (policy v2+), and is there an objective policy fact that allows an automatic
denial (R-08).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

from returnguard.models import LineContext, PolicyResult
from returnguard.policy.loader import canonical_reason, is_v4, reason_fault

OBJECTIVE_DENY_CODES = {"outside_return_window", "final_sale", "item_not_returned"}
NO_FEE_REASONS = {"damaged", "wrong_item", "not_received"}
GOOD_CONDITIONS = {"new", "like_new"}
# Reasons that claim the item was damaged or faulty ("damaged" is the pre-v4 code, read as defect_doa from v4).
DAMAGE_REASONS = {"damaged", "defect_doa", "carrier_damage"}
# Where a damaged item goes on the rules-only path; any other category is liquidated (docs/policy.md CAT-*).
DAMAGED_DISPOSITION = {"electronics": "return_to_vendor"}


def damaged_disposition(category: str) -> str:
    return DAMAGED_DISPOSITION.get(category, "liquidate")


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def norm_sku(sku: str | None) -> str | None:
    """Tolerate WMS format noise: case, spaces, missing dash ('ELE0012' == 'ELE-0012')."""
    if sku is None:
        return None
    s = sku.strip().upper().replace(" ", "")
    if "-" not in s and len(s) > 3:
        s = f"{s[:3]}-{s[3:]}"
    return s


def money(x: float) -> float:
    return round(x + 1e-9, 2)


def evaluate(
    *,
    claim_reason: str,
    claim_lines: Iterable[dict],
    case_id: str,
    order: dict,
    charge: dict,
    inspections: dict[str, dict],
    rules: dict,
    requested_at: datetime | None = None,
    evidence_ids: dict[str, str] | None = None,
) -> PolicyResult:
    """
    claim_lines: [{"return_line_id", "line_id", "qty", "reason_code"}]
    order:       store order payload with "lines" (category, final_sale, line_total, sku)
    charge:      payments payload with "captured_amount" and "refunded_total"
    inspections: return_line_id -> {"scanned_sku", "condition", ...}
    """
    requested_at = requested_at or datetime.now(UTC)
    evidence_ids = evidence_ids or {}
    delivered_at = parse_ts(order.get("delivered_at"))
    order_lines = {ln["line_id"]: ln for ln in order.get("lines", [])}

    # Payments is the source of truth for money; take the larger refunded figure if the two disagree.
    refunded = max(float(charge.get("refunded_total", 0.0)), float(order.get("refunded_to_date", 0.0)))
    v4 = is_v4(rules)
    human: list[str] = []
    dispute = bool(v4 and charge.get("bank_dispute_open"))
    if v4:
        # PAY-CB-02: money the bank has already taken back counts as a prior refund.
        refunded += float(charge.get("bank_reversed_total", 0.0))
        if dispute:
            human.append("the order has an open bank dispute: no automatic money action (PAY-CB-01)")
    balance = money(float(charge.get("captured_amount", order.get("captured_amount", 0.0))) - refunded)

    remaining = balance
    # POL-SHIP: original shipping goes back in proportion to the returned lines' share of the order value.
    shipping = float(order.get("shipping", 0.0)) if v4 else 0.0
    order_value = sum(float(ln.get("allocated_total") if ln.get("allocated_total") is not None else ln["line_total"])
                      for ln in order.get("lines", [])) or 1.0
    contexts: list[LineContext] = []
    ambiguity: list[str] = []

    for cl in claim_lines:
        ol = order_lines.get(cl["line_id"])
        if ol is None:
            raise ValueError(f"line {cl['line_id']} is not on order {order.get('order_id')}")
        category = ol["category"]
        if category not in rules["return_window_days"] or category not in rules["restocking_fee_rate"]:
            # A category the policy doesn't list has no window or fee: a person decides (CAT-SOURCE).
            raise ValueError(f"line {cl['line_id']}: category '{category}' is not in policy "
                             f"{rules['policy_version']}")
        reason = canonical_reason(rules, cl.get("reason_code") or claim_reason)
        window = int(rules["return_window_days"][category])
        insp = inspections.get(cl["return_line_id"])
        condition = (insp or {}).get("condition") or None
        scanned = norm_sku((insp or {}).get("scanned_sku"))
        sku = norm_sku(ol["sku"])
        sku_matches = None if scanned is None else scanned == sku

        days = (requested_at - delivered_at).days if delivered_at else None
        within = True if reason == "not_received" or days is None else days <= window

        qty_ratio = min(1.0, cl["qty"] / max(1, int(ol["qty"])))
        base = float(ol["line_total"])
        if v4 and float(order.get("discount_total", 0.0)) > 0:
            # POL-ALLOC-01: the line's share of the order discount was fixed at order time and stored on the order.
            if ol.get("allocated_total") is None:
                human.append(f"{cl['return_line_id']}: the order's discount allocation is missing (POL-ALLOC-01)")
            else:
                base = float(ol["allocated_total"])
        line_total = money(base * qty_ratio)
        fee_rate = float(rules["restocking_fee_rate"][category])
        standard_fee = money(line_total * fee_rate)
        if v4:
            fr = rules["fault_rules"]
            waived = (reason_fault(rules, reason) in fr["fee_waived_when_fault_in"]
                      or (fr["fee_waived_when_inspected_damaged"] and condition == "damaged"))
        else:
            waived = reason in NO_FEE_REASONS or condition == "damaged"
        fee = 0.0 if waived else standard_fee
        gift = 0.0
        if v4 and ol.get("gift_kept_value") and not ol.get("gift_returned"):
            gift = money(float(ol["gift_kept_value"]))        # POL-GWP-01: the kept gift's stated value
        ship = 0.0
        if v4 and shipping and reason_fault(rules, reason) in rules["fault_rules"]["original_shipping_refund_when_fault_in"]:
            ship = money(shipping * line_total / order_value)
        max_ref = money(min(max(0.0, line_total - fee - gift) + ship, remaining))
        max_ref = max(0.0, max_ref)
        # Policy v2: a partial refund is a fixed share of what the line could refund, not a judgement call.
        rate = rules.get("partial_refund_rate")
        partial = None if rate is None else money(min((line_total - fee) * float(rate), max_ref))

        deny_code = None
        if not within:
            deny_code = "outside_return_window"
        elif (ol.get("final_sale") and reason != "not_received" and condition != "damaged"
              and sku_matches is not False and insp is not None):
            deny_code = "final_sale"

        # Policy v3: damage claimed but not confirmed by the inspection -> the policy outcome, never a denial.
        required = None
        unconfirmed = rules.get("unconfirmed_damage")
        claims_damage = (reason in rules["fault_rules"]["unconfirmed_merchant_or_carrier_claim"]["applies_to"]
                         if v4 else reason == "damaged")
        if deny_code is None and unconfirmed and claims_damage and condition is not None and condition != "damaged":
            required = "partial_refund"
            if unconfirmed == "higher_of_partial_or_changed_mind":
                # POL-UNCONFIRMED-V4: never less than a changed-mind return in the same inspected condition.
                changed_mind = line_total - standard_fee
                if condition == "used":
                    changed_mind *= float(rate)
                partial = money(min(max((line_total - fee) * float(rate), changed_mind), max_ref))

        if deny_code is None:
            remaining = money(remaining - max_ref)
            ambiguity += _ambiguity(cl["return_line_id"], reason, condition, sku_matches, insp, delivered_at, order)
            if v4 and reason == "wrong_item" and sku_matches:
                human.append(f"{cl['return_line_id']}: wrong-item claim but the scanned SKU matches the order")

        contexts.append(LineContext(
            return_line_id=cl["return_line_id"], line_id=cl["line_id"], sku=ol["sku"], category=category,
            qty=cl["qty"], line_total=line_total, final_sale=bool(ol.get("final_sale")), reason_code=reason,
            condition=condition, scanned_sku=scanned, sku_matches=sku_matches, days_since_delivery=days,
            window_days=window, within_window=within, restocking_fee=fee,
            max_refundable=0.0 if deny_code else max_ref, objective_deny_code=deny_code,
            partial_refund_amount=None if (deny_code or partial is None) else partial,
            required_resolution=required, fault=reason_fault(rules, reason), gift_deduction=gift,
            shipping_refund=ship if max_ref else 0.0,
            evidence_ids=[e for e in (evidence_ids.get("order"), evidence_ids.get("charge"),
                                      evidence_ids.get(f"inspection:{cl['return_line_id']}")) if e],
        ))

    total = money(sum(c.max_refundable for c in contexts))
    return PolicyResult(
        policy_version=rules["policy_version"], lines=contexts, order_refundable_balance=balance,
        total_max_refundable=total, unambiguous=not ambiguity and not human, ambiguity_reasons=ambiguity,
        human_reasons=human, bank_dispute_open=dispute,
    )


def _ambiguity(rl_id, reason, condition, sku_matches, insp, delivered_at, order) -> list[str]:
    """Evidence that conflicts with the claim, or is missing. Any of these rules out the fast path."""
    out = []
    if reason == "not_received":
        if delivered_at is not None and order.get("carrier_proof_of_delivery"):
            out.append(f"{rl_id}: claim says not received but carrier shows proof of delivery")
        return out
    if insp is None:
        out.append(f"{rl_id}: no inspection on file")
        return out
    if condition is None:
        out.append(f"{rl_id}: inspection has no condition code")
    if reason in DAMAGE_REASONS and condition not in (None, "damaged"):
        out.append(f"{rl_id}: claimed damaged but inspected as {condition}")
    if reason == "wrong_item" and sku_matches:
        out.append(f"{rl_id}: claimed wrong item but scanned SKU matches the order")
    if reason in ("not_as_described", "final_sale_dispute") and condition not in GOOD_CONDITIONS | {"damaged"}:
        out.append(f"{rl_id}: returned in '{condition}' condition")
    return out


def deterministic_decision(policy: PolicyResult) -> dict:
    """Tier 1 fast path (FR-09): a Decision dict produced by rules alone."""
    lines = []
    for c in policy.lines:
        if c.objective_deny_code:
            lines.append({"return_line_id": c.return_line_id, "resolution": "deny", "refund_amount": 0.0,
                              "disposition": "none", "denial_reason_code": c.objective_deny_code,
                              "rationale": f"Objective policy fact: {c.objective_deny_code.replace('_', ' ')}.",
                              "evidence_ids": c.evidence_ids})
            continue
        if c.required_resolution == "partial_refund" and c.partial_refund_amount is not None:
            lines.append({"return_line_id": c.return_line_id, "resolution": "partial_refund",
                          "refund_amount": c.partial_refund_amount, "disposition": "refurbish",
                          "denial_reason_code": None,
                          "rationale": "Damage claimed but not confirmed by inspection: policy partial refund.",
                          "evidence_ids": c.evidence_ids})
            continue
        if c.reason_code == "not_received":
            disp = "none"
        elif c.condition == "damaged":
            disp = damaged_disposition(c.category)
        else:
            disp = "restock"
        lines.append({"return_line_id": c.return_line_id, "resolution": "full_refund", "refund_amount": c.max_refundable,
                          "disposition": disp, "denial_reason_code": None,
                          "rationale": "Claim matches evidence and policy; refund the maximum allowed.",
                          "evidence_ids": c.evidence_ids})
    return {"lines": lines, "overall_rationale": "Tier 1: policy unambiguous, low risk, low amount.", "self_rating": 1.0}


def note_mismatch(rules: dict, claim_reason: str, claimed_issue: str | None) -> str | None:
    """RC-MAP-01 (policy v4+): the reason the customer picked and the issue their note describes disagree.
    That is conflicting evidence: it rules out the fast path and is never a denial by itself."""
    if not is_v4(rules) or not claimed_issue:
        return None
    picked, described = canonical_reason(rules, claim_reason), canonical_reason(rules, claimed_issue)
    if picked == described:
        return None
    return f"the reason picked ({picked}) and the note ({described}) disagree (RC-MAP-01)"
