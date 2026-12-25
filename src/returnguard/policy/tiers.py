"""Tier routing (BRD §9.1) and the decision gate (R-06, R-07, R-08). Pure functions."""

from __future__ import annotations

from dataclasses import dataclass, field

from returnguard.models import Decision, PolicyResult
from returnguard.policy.engine import OBJECTIVE_DENY_CODES
from returnguard.policy.loader import is_v4


@dataclass
class TierResult:
    tier: int
    reasons: list[str] = field(default_factory=list)


def route_tier(*, policy: PolicyResult, risk_score: float | None, risk_unavailable: bool,
               kill_switch: bool, rules: dict, claim_reason: str, proof_of_delivery: bool,
               manipulation: bool = False) -> TierResult:
    t = rules["tiers"]
    amount = policy.total_max_refundable
    reasons: list[str] = []
    if kill_switch:
        reasons.append("kill switch is on (R-07)")
    if risk_unavailable or risk_score is None:
        reasons.append("risk service unavailable (FR-06)")
    elif risk_score > t["tier2_max_risk"]:
        reasons.append(f"risk {risk_score:.2f} > {t['tier2_max_risk']}")
    if amount > t["tier2_max_amount"]:
        reasons.append(f"amount ${amount:.2f} > ${t['tier2_max_amount']}")
    if claim_reason == "not_received" and proof_of_delivery:
        reasons.append("not-received claim against proof of delivery: any denial would rest on suspicion (R-08)")
    reasons += policy.human_reasons          # v4: open bank dispute, missing discount allocation, ...
    if reasons:
        return TierResult(3, reasons)
    if manipulation and is_v4(rules) and rules["manipulation_attempt"]["rules_out_tier_1"]:
        # FR-03: an attempt to instruct the AI rules out the fast path; it is never a denial by itself.
        return TierResult(2, ["manipulation attempt in the note rules out Tier 1 (FR-03)"])
    if policy.unambiguous and risk_score is not None and risk_score < t["tier1_max_risk"] \
            and amount < t["tier1_max_amount"]:
        return TierResult(1, ["policy unambiguous, low risk, low amount"])
    why = policy.ambiguity_reasons[:3] or ["amount or risk above Tier 1 limits"]
    return TierResult(2, why)


def human_required(*, decision: Decision, tier: int, risk_score: float | None, risk_unavailable: bool,
                   confidence: float | None, validation_failed: bool, kill_switch: bool,
                   budget_exceeded: bool, rules: dict, policy_lines: list[dict] | None = None,
                   human_reasons: list[str] | None = None) -> list[str]:
    """The confidence gate. Empty list = may auto-execute. Hard rules win over any score.

    policy_lines: the policy engine's per-line facts. An item that was inspected but has no condition
    recorded goes to a person: the refund depends on the item's state, and the AI can only guess it. A denial is
    objective only if the engine found the same fact for that line (objective_deny_code in policy_lines).
    """
    t = rules["tiers"]
    out = []
    if kill_switch:
        out.append("kill switch is on (R-07)")
    if tier == 3:
        out.append("Tier 3 case (mandatory human)")
    if validation_failed:
        out.append("validation failed twice (R-06)")
    if budget_exceeded:
        out.append("per-case AI cost cap reached")
    if risk_unavailable or risk_score is None:
        out.append("risk service unavailable (R-06)")
    elif risk_score > t["tier2_max_risk"]:
        out.append(f"risk {risk_score:.2f} above {t['tier2_max_risk']} (R-06)")
    if decision.total_refund > t["tier2_max_amount"]:
        out.append(f"refund ${decision.total_refund:.2f} above ${t['tier2_max_amount']} (R-06)")
    # A denial needs no person only when the engine itself established that fact for the line. The code alone is not
    # enough: the AI could write `final_sale` on a line the engine did not find to be final sale.
    found = None if policy_lines is None else {pl["return_line_id"]: pl.get("objective_deny_code") for pl in policy_lines}
    for line in decision.lines:
        if line.resolution.value != "deny":
            continue
        code = line.denial_reason_code
        if code not in OBJECTIVE_DENY_CODES or (found is not None and found.get(line.return_line_id) != code):
            out.append(f"{line.return_line_id}: denial not based on an objective policy fact (R-08)")
    for pl in policy_lines or []:
        if pl.get("scanned_sku") is not None and not pl.get("condition"):
            out.append(f"{pl['return_line_id']}: inspection recorded no condition, so a person must judge the item")
    out += human_reasons or []               # v4: facts the policy engine found that always need a person
    if tier == 2 and (confidence is None or confidence < rules["confidence_threshold"]):
        out.append(f"confidence {confidence if confidence is not None else 'n/a'} below threshold "
                   f"{rules['confidence_threshold']}")
    return out
