from datetime import datetime, timezone

from returnguard.models import PolicyResult
from returnguard.policy import engine, tiers

REQ = datetime(2026, 5, 10, tzinfo=timezone.utc)


def _eval(order, charge, rules, reason, lines, insp, when=REQ):
    return engine.evaluate(claim_reason=reason, claim_lines=lines, case_id="C1", order=order, charge=charge,
                           inspections=insp, rules=rules, requested_at=when)


def test_clean_damage_claim_is_unambiguous(order, charge, rules):
    p = _eval(order, charge, rules, "damaged", [{"return_line_id": "C1-R1", "line_id": "O1-L1", "qty": 1}],
              {"C1-R1": {"scanned_sku": "app0001", "condition": "damaged"}})
    line = p.lines[0]
    assert line.within_window and line.sku_matches  # SKU format noise tolerated
    assert line.restocking_fee == 0 and line.max_refundable == 60.0
    assert p.unambiguous


def test_restocking_fee_applies_to_electronics_not_as_described(order, charge, rules):
    p = _eval(order, charge, rules, "not_as_described", [{"return_line_id": "C1-R1", "line_id": "O1-L2", "qty": 1}],
              {"C1-R1": {"scanned_sku": "ELE-0002", "condition": "new"}})
    assert p.lines[0].restocking_fee == 13.5 and p.lines[0].max_refundable == 76.5


def test_outside_window_is_objective_deny(order, charge, rules):
    late = datetime(2026, 7, 1, tzinfo=timezone.utc)
    p = _eval(order, charge, rules, "late_return", [{"return_line_id": "C1-R1", "line_id": "O1-L1", "qty": 1}],
              {"C1-R1": {"scanned_sku": "APP-0001", "condition": "new"}}, when=late)
    assert p.lines[0].objective_deny_code == "outside_return_window"
    assert p.lines[0].max_refundable == 0


def test_max_refundable_capped_by_prior_refunds(order, rules):
    charge = {"captured_amount": 150.0, "refunded_total": 120.0}
    p = _eval(order, charge, rules, "damaged", [{"return_line_id": "C1-R1", "line_id": "O1-L1", "qty": 1}],
              {"C1-R1": {"scanned_sku": "APP-0001", "condition": "damaged"}})
    assert p.order_refundable_balance == 30.0 and p.lines[0].max_refundable == 30.0   # R-01


def test_conflicting_inspection_is_ambiguous(order, charge, rules):
    p = _eval(order, charge, rules, "damaged", [{"return_line_id": "C1-R1", "line_id": "O1-L1", "qty": 1}],
              {"C1-R1": {"scanned_sku": "APP-0001", "condition": "like_new"}})
    assert not p.unambiguous and "inspected as like_new" in p.ambiguity_reasons[0]


def _policy(amount=40.0, unambiguous=True):
    return PolicyResult(policy_version="v1", lines=[], order_refundable_balance=amount,
                        total_max_refundable=amount, unambiguous=unambiguous)


def test_tier_routing(rules):
    kw = dict(risk_unavailable=False, kill_switch=False, rules=rules, claim_reason="damaged", proof_of_delivery=True)
    assert tiers.route_tier(policy=_policy(40), risk_score=0.1, **kw).tier == 1
    assert tiers.route_tier(policy=_policy(120), risk_score=0.1, **kw).tier == 2
    assert tiers.route_tier(policy=_policy(40, False), risk_score=0.1, **kw).tier == 2
    assert tiers.route_tier(policy=_policy(300), risk_score=0.1, **kw).tier == 3
    assert tiers.route_tier(policy=_policy(40), risk_score=0.8, **kw).tier == 3


def test_risk_unavailable_and_kill_switch_force_tier3(rules):
    base = dict(policy=_policy(40), rules=rules, claim_reason="damaged", proof_of_delivery=True)
    assert tiers.route_tier(risk_score=None, risk_unavailable=True, kill_switch=False, **base).tier == 3
    assert tiers.route_tier(risk_score=0.1, risk_unavailable=False, kill_switch=True, **base).tier == 3


def test_not_received_against_proof_of_delivery_goes_to_human(rules):
    t = tiers.route_tier(policy=_policy(40), risk_score=0.1, risk_unavailable=False, kill_switch=False, rules=rules,
                         claim_reason="not_received", proof_of_delivery=True)
    assert t.tier == 3
