from datetime import UTC, datetime

from returnguard.models import PolicyResult
from returnguard.policy import engine, tiers

REQ = datetime(2026, 5, 10, tzinfo=UTC)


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
    late = datetime(2026, 7, 1, tzinfo=UTC)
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
    kw = {"risk_unavailable": False, "kill_switch": False, "rules": rules, "claim_reason": "damaged", "proof_of_delivery": True}
    assert tiers.route_tier(policy=_policy(40), risk_score=0.1, **kw).tier == 1
    assert tiers.route_tier(policy=_policy(120), risk_score=0.1, **kw).tier == 2
    assert tiers.route_tier(policy=_policy(40, False), risk_score=0.1, **kw).tier == 2
    assert tiers.route_tier(policy=_policy(300), risk_score=0.1, **kw).tier == 3
    assert tiers.route_tier(policy=_policy(40), risk_score=0.8, **kw).tier == 3


def test_risk_unavailable_and_kill_switch_force_tier3(rules):
    base = {"policy": _policy(40), "rules": rules, "claim_reason": "damaged", "proof_of_delivery": True}
    assert tiers.route_tier(risk_score=None, risk_unavailable=True, kill_switch=False, **base).tier == 3
    assert tiers.route_tier(risk_score=0.1, risk_unavailable=False, kill_switch=True, **base).tier == 3


def test_not_received_against_proof_of_delivery_goes_to_human(rules):
    t = tiers.route_tier(policy=_policy(40), risk_score=0.1, risk_unavailable=False, kill_switch=False, rules=rules,
                         claim_reason="not_received", proof_of_delivery=True)
    assert t.tier == 3


def test_policy_v2_fixes_the_partial_refund_amount(order, charge):
    from returnguard.policy.loader import load_policy
    v2, v1 = load_policy("v2"), load_policy("v1")
    # Electronics, worn: $90 line, 15% restocking fee -> refundable $76.50, partial = half = $38.25.
    lines = [{"return_line_id": "C1-R1", "line_id": "O1-L2", "qty": 1}]
    insp = {"C1-R1": {"scanned_sku": "ELE-0002", "condition": "used"}}
    p = _eval(order, charge, v2, "not_as_described", lines, insp)
    assert p.policy_version == "v2"
    assert p.lines[0].max_refundable == 76.5 and p.lines[0].partial_refund_amount == 38.25
    # Damaged claim on an undamaged item: no fee, so half the line.
    p = _eval(order, charge, v2, "damaged", [{"return_line_id": "C1-R1", "line_id": "O1-L1", "qty": 1}],
              {"C1-R1": {"scanned_sku": "APP-0001", "condition": "like_new"}})
    assert p.lines[0].partial_refund_amount == 30.0
    # v1 has no rule, so no fixed amount.
    assert _eval(order, charge, v1, "not_as_described", lines, insp).lines[0].partial_refund_amount is None


def test_partial_amount_is_capped_by_what_is_left_on_the_order(order, charge):
    from returnguard.policy.loader import load_policy
    low = {**charge, "refunded_total": 130.0}  # only $20 left on a $150 order
    p = _eval(order, low, load_policy("v2"), "damaged", [{"return_line_id": "C1-R1", "line_id": "O1-L1", "qty": 1}],
              {"C1-R1": {"scanned_sku": "APP-0001", "condition": "like_new"}})
    assert p.lines[0].max_refundable == 20.0 and p.lines[0].partial_refund_amount == 20.0


def test_a_case_finishes_on_the_policy_version_it_started_with():
    from returnguard.policy.loader import case_policy, case_version, load_policy, policy_versions
    assert policy_versions() == ["v1", "v2", "v3", "v4.1"]
    # not started yet: the active version (POLICY_VERSION, default v2)
    assert case_version({"case_id": "RC1"}) is None
    assert case_policy({"case_id": "RC1"})["policy_version"] == load_policy()["policy_version"]
    # pinned field wins over everything else
    assert case_policy({"case_id": "RC1", "policy_version": "v1",
                        "policy": {"policy_version": "v2"}})["policy_version"] == "v1"
    # checkpoint from before pinning: the engine's stamped version, then the case's policy evidence
    assert case_version({"case_id": "RC1", "policy": {"policy_version": "v1"}}) == "v1"
    ev = {"RC1:policy": {"evidence_id": "RC1:policy", "source": "policy", "payload": {"policy_version": "v1"}}}
    assert case_version({"case_id": "RC1", "evidence": ev}) == "v1"
    assert "partial_refund_rate" not in case_policy({"case_id": "RC1", "evidence": ev})


def _damaged(order, charge, condition, rules, line="O1-L1", when=REQ):
    return _eval(order, charge, rules, "damaged", [{"return_line_id": "C1-R1", "line_id": line, "qty": 1}],
                 {"C1-R1": {"scanned_sku": "APP-0001" if line == "O1-L1" else "ELE-0002", "condition": condition}},
                 when=when).lines[0]


def test_policy_v3_settles_damage_the_inspection_did_not_confirm(order, charge):
    from returnguard.policy.loader import load_policy
    v2, v3 = load_policy("v2"), load_policy("v3")
    for cond in ("like_new", "new", "used"):
        line = _damaged(order, charge, cond, v3)
        assert line.required_resolution == "partial_refund" and line.partial_refund_amount == 30.0  # half of $60
        assert _damaged(order, charge, cond, v2).required_resolution is None  # v2 leaves it to the AI
    assert _damaged(order, charge, "damaged", v3).required_resolution is None   # confirmed: full refund
    assert _damaged(order, charge, None, v3).required_resolution is None        # no condition: a person decides
    # electronics carries a 15% fee on other reasons, but damaged claims don't: still half the line
    assert _damaged(order, charge, "like_new", v3, line="O1-L2").partial_refund_amount == 45.0


def test_objective_denials_still_win_over_unconfirmed_damage(order, charge):
    from datetime import timedelta

    from returnguard.policy.loader import load_policy
    late = _damaged(order, charge, "like_new", load_policy("v3"), when=REQ + timedelta(days=40))
    assert late.objective_deny_code == "outside_return_window" and late.required_resolution is None
    sale = {**order, "lines": [{**order["lines"][0], "final_sale": True}, order["lines"][1]]}
    fs = _damaged(sale, charge, "like_new", load_policy("v3"))
    assert fs.objective_deny_code == "final_sale" and fs.required_resolution is None


def test_rules_only_path_follows_the_required_outcome(order, charge):
    from returnguard.policy.loader import load_policy
    p = _eval(order, charge, load_policy("v3"), "damaged", [{"return_line_id": "C1-R1", "line_id": "O1-L1", "qty": 1}],
              {"C1-R1": {"scanned_sku": "APP-0001", "condition": "like_new"}})
    line = engine.deterministic_decision(p)["lines"][0]
    assert (line["resolution"], line["refund_amount"], line["disposition"]) == ("partial_refund", 30.0, "refurbish")


def test_policy_v3_needs_a_partial_rate():
    import pytest

    from returnguard.policy.loader import _check, load_policy
    bad = {k: v for k, v in load_policy("v3").items() if k != "partial_refund_rate"}
    with pytest.raises(ValueError, match="needs partial_refund_rate"):
        _check(bad)
    with pytest.raises(ValueError, match="unconfirmed_damage must be one of"):
        _check({**load_policy("v3"), "unconfirmed_damage": "deny"})


def test_a_category_the_policy_does_not_list_goes_to_a_person(order, charge, rules):
    import copy

    import pytest
    odd = copy.deepcopy(order)
    odd["lines"][0]["category"] = "garden"
    with pytest.raises(ValueError, match="category 'garden' is not in policy"):   # CAT-SOURCE: node escalates
        _eval(odd, charge, rules, "damaged", [{"return_line_id": "C1-R1", "line_id": "O1-L1", "qty": 1}],
              {"C1-R1": {"scanned_sku": "APP-0001", "condition": "damaged"}})


def test_damaged_electronics_go_back_to_the_vendor():
    assert engine.damaged_disposition("electronics") == "return_to_vendor"
    assert engine.damaged_disposition("apparel") == "liquidate"
