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

OBJECTIVE_DENY_CODES = {"outside_return_window", "final_sale", "item_not_returned"}
NO_FEE_REASONS = {"damaged", "wrong_item", "not_received"}
GOOD_CONDITIONS = {"new", "like_new"}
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
    balance = money(float(charge.get("captured_amount", order.get("captured_amount", 0.0))) - refunded)

    remaining = balance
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
        reason = cl.get("reason_code") or claim_reason
        window = int(rules["return_window_days"][category])
        insp = inspections.get(cl["return_line_id"])
        condition = (insp or {}).get("condition") or None
        scanned = norm_sku((insp or {}).get("scanned_sku"))
        sku = norm_sku(ol["sku"])
        sku_matches = None if scanned is None else scanned == sku

        days = (requested_at - delivered_at).days if delivered_at else None
        within = True if reason == "not_received" or days is None else days <= window

        qty_ratio = min(1.0, cl["qty"] / max(1, int(ol["qty"])))
        line_total = money(float(ol["line_total"]) * qty_ratio)
        fee_rate = float(rules["restocking_fee_rate"][category])
        fee = 0.0 if (reason in NO_FEE_REASONS or condition == "damaged") else money(line_total * fee_rate)
        max_ref = money(min(line_total - fee, remaining))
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
        if (deny_code is None and rules.get("unconfirmed_damage") and reason == "damaged"
                and condition is not None and condition != "damaged"):
            required = rules["unconfirmed_damage"]

        if deny_code is None:
            remaining = money(remaining - max_ref)
            ambiguity += _ambiguity(cl["return_line_id"], reason, condition, sku_matches, insp, delivered_at, order)

        contexts.append(LineContext(
            return_line_id=cl["return_line_id"], line_id=cl["line_id"], sku=ol["sku"], category=category,
            qty=cl["qty"], line_total=line_total, final_sale=bool(ol.get("final_sale")), reason_code=reason,
            condition=condition, scanned_sku=scanned, sku_matches=sku_matches, days_since_delivery=days,
            window_days=window, within_window=within, restocking_fee=fee,
            max_refundable=0.0 if deny_code else max_ref, objective_deny_code=deny_code,
            partial_refund_amount=None if (deny_code or partial is None) else partial,
            required_resolution=required,
            evidence_ids=[e for e in (evidence_ids.get("order"), evidence_ids.get("charge"),
                                      evidence_ids.get(f"inspection:{cl['return_line_id']}")) if e],
        ))

    total = money(sum(c.max_refundable for c in contexts))
    return PolicyResult(
        policy_version=rules["policy_version"], lines=contexts, order_refundable_balance=balance,
        total_max_refundable=total, unambiguous=not ambiguity, ambiguity_reasons=ambiguity,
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
    if reason == "damaged" and condition not in (None, "damaged"):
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
