"""Policy v4.1 (policy_v4.1.yaml, docs/policy.md sections marked `Applies: v4+`), tied to what the code does.

v1 to v3 keep their own tests; these cover only what v4.1 adds or changes.
"""

import copy
from datetime import UTC, datetime

import pytest
from policy_doc import says

from returnguard.graph import nodes
from returnguard.guardrails import budget, confidence
from returnguard.guardrails.validator import validate
from returnguard.models import Decision, LineDecision, PolicyResult
from returnguard.policy import engine, tiers
from returnguard.policy.loader import _check, canonical_reason, load_policy, policy_versions, reason_fault

V4 = load_policy("v4.1")
REQ = datetime(2026, 5, 10, tzinfo=UTC)      # day 8 after delivery
EIDS = {"order": "E-order", "charge": "E-charge", "inspection:C1-R1": "E-insp1", "inspection:C1-R2": "E-insp2"}
EVID = {e: {"evidence_id": e} for e in EIDS.values()}


def evaluate(order, charge, reason, inspections, *, line_id="O1-L2", rules=V4, qty=1, when=REQ):
    claim_lines = [{"return_line_id": "C1-R1", "line_id": line_id, "qty": qty}]
    return engine.evaluate(claim_reason=reason, claim_lines=claim_lines, case_id="C1", order=order, charge=charge,
                           inspections=inspections, rules=rules, requested_at=when, evidence_ids=EIDS)


def insp(condition, sku="ELE-0002"):
    return {"C1-R1": {"scanned_sku": sku, "condition": condition}}


# ---------------------------------------------------------------- the policy file

def test_v4_1_is_the_active_version_and_loads_alongside_the_older_ones():
    assert policy_versions() == ["v1", "v2", "v3", "v4.1"]
    assert load_policy()["policy_version"] == "v4.1" and load_policy("v3")["policy_version"] == "v3"


def test_the_v4_blocks_must_agree_with_the_numbers_the_engine_reads():
    t = copy.deepcopy(V4)
    t["tiers"]["tier_1"]["claim_total_below"] = 100
    with pytest.raises(ValueError, match="claim_total_below"):
        _check(t)
    bad = {**V4, "confidence": {**V4["confidence"], "weights": {"evidence_completeness": 0.5, "agreement": 0.7}}}
    with pytest.raises(ValueError, match="summing to 1"):
        _check(bad)
    bad = {**V4, "reason_codes": {**V4["reason_codes"], "remorse": {"fault": "nobody"}}}
    with pytest.raises(ValueError, match="fault must be one of"):
        _check(bad)
    bad = {**V4, "budget": {"avg_target_per_case": 0.05, "hard_cap_per_case": 0.01}}
    with pytest.raises(ValueError, match="hard_cap_per_case"):
        _check(bad)


# ---------------------------------------------------------------- reason codes and fault

def test_each_reason_code_carries_its_fault_and_the_old_codes_are_read_as_new_ones():
    says("RC-FAULT-01", "The reason-code table sets the fault, never the AI.")
    says("RC-LEGACY-01", "Cases recorded under the older code `damaged` are read as `defect_doa`.")
    faults = {"remorse": "buyer", "fit_issue": "buyer", "defect_doa": "merchant", "carrier_damage": "carrier",
              "wrong_item": "merchant", "not_as_described": "merchant", "not_received": "carrier",
              "final_sale_dispute": "evidence"}
    assert {r: reason_fault(V4, r) for r in faults} == faults
    assert canonical_reason(V4, "damaged") == "defect_doa" and canonical_reason(V4, "late_return") == "remorse"
    assert canonical_reason(load_policy("v3"), "damaged") == "damaged" and reason_fault(load_policy("v3"), "damaged") is None


@pytest.mark.parametrize("reason,condition,fee", [
    ("remorse", "new", 13.5), ("fit_issue", "like_new", 13.5),         # buyer fault: the fee stands
    ("defect_doa", "damaged", 0.0), ("carrier_damage", "damaged", 0.0),
    ("wrong_item", "new", 0.0), ("not_as_described", "new", 0.0),      # merchant fault: waived
    ("remorse", "damaged", 0.0),                                       # inspected damaged: waived whatever the code
    ("final_sale_dispute", "new", 13.5)])
def test_the_restocking_fee_is_waived_by_fault_or_by_inspected_damage(order, charge, reason, condition, fee):
    says("RC-FAULT-02", "The electronics restocking fee is waived when the fault is merchant or carrier, or when the "
                        "inspection records the item as damaged (whatever the reason code).")
    p = evaluate(order, charge, reason, insp(condition))
    assert p.lines[0].restocking_fee == fee and p.lines[0].fault == reason_fault(V4, reason)


# ---------------------------------------------------------------- unconfirmed damage pays the higher amount

@pytest.mark.parametrize("condition,expected", [
    ("like_new", 76.5),     # changed-mind: $90 - $13.50 fee = $76.50, more than 50% of $90
    ("new", 76.5),
    ("used", 45.0)])        # changed-mind used: 50% of $76.50 = $38.25, less than 50% of $90
def test_unconfirmed_defect_pays_the_higher_of_half_and_the_changed_mind_amount(order, charge, condition, expected):
    says("POL-UNCONFIRMED-V4", "the restocking fee is waived and the line gets the higher of (a) 50% of its line value "
                               "and (b) what it would get as a changed-mind (`remorse`) return in its inspected "
                               "condition")
    for reason in ("defect_doa", "carrier_damage", "damaged"):       # "damaged" is the legacy alias
        line = evaluate(order, charge, reason, insp(condition)).lines[0]
        assert line.required_resolution == "partial_refund" and line.restocking_fee == 0.0
        assert line.partial_refund_amount == expected


def test_the_worked_example_from_the_policy_headphones_200(order, charge):
    says("POL-UNCONFIRMED-V4", "inspected `like_new`: changed-mind amount $200.00 - $30.00 = $170.00 beats 50% = "
                               "$100.00, so the refund is $170.00.")
    order["lines"][1].update(line_total=200.0)
    charge["captured_amount"] = order["captured_amount"] = 260.0
    assert evaluate(order, charge, "defect_doa", insp("like_new")).lines[0].partial_refund_amount == 170.0
    assert evaluate(order, charge, "defect_doa", insp("used")).lines[0].partial_refund_amount == 100.0
    # a changed-mind return of the same item in the same condition, for comparison
    assert evaluate(order, charge, "remorse", insp("used")).lines[0].partial_refund_amount == 85.0


def test_a_confirmed_defect_is_a_full_refund_and_a_buyer_fault_claim_is_never_unconfirmed(order, charge):
    p = evaluate(order, charge, "defect_doa", insp("damaged")).lines[0]
    assert p.required_resolution is None and p.max_refundable == 90.0
    assert evaluate(order, charge, "remorse", insp("like_new")).lines[0].required_resolution is None


def test_the_system_must_pay_the_policy_amount_and_a_reviewer_may_not_be_bound_by_it(order, charge):
    p = evaluate(order, charge, "defect_doa", insp("like_new"))
    ok = Decision(lines=[LineDecision(return_line_id="C1-R1", resolution="partial_refund", refund_amount=76.5,
                                      disposition="refurbish", evidence_ids=["E-order", "E-charge"])])
    assert validate(ok, p, EVID).ok
    full = Decision(lines=[LineDecision(return_line_id="C1-R1", resolution="full_refund", refund_amount=90.0,
                                        disposition="refurbish", evidence_ids=["E-order", "E-charge"])])
    errors = " ".join(validate(full, p, EVID).errors)
    assert "EV-01" in errors and "required_resolution" in errors
    assert validate(full, p, EVID, decided_by_human=True).ok


def test_defect_claims_inspected_as_fine_are_conflicting_evidence_never_tier_1(order, charge):
    says("POL-UNCONFIRMED-V4", "A claim whose reason code and note disagree is conflicting evidence "
                               "(POL-AMBIGUITY) and is never Tier 1.")
    p = evaluate(order, charge, "carrier_damage", insp("like_new"))
    assert not p.unambiguous and "claimed damaged but inspected as like_new" in p.ambiguity_reasons[0]


# ---------------------------------------------------------------- promotions and bank disputes

def test_discounts_use_the_allocation_fixed_at_order_time_and_a_missing_one_goes_to_a_person(order, charge):
    says("POL-ALLOC-01", "An order whose discount allocation is missing is treated as missing evidence and a person "
                         "decides.")
    order["discount_total"] = 20.0
    order["lines"][0]["allocated_total"] = 50.0          # the $60 jacket paid $50 after its share of the coupon
    p = evaluate(order, charge, "remorse", {"C1-R1": {"scanned_sku": "APP-0001", "condition": "new"}}, line_id="O1-L1")
    assert p.lines[0].line_total == 50.0 and p.lines[0].max_refundable == 50.0 and not p.human_reasons
    missing = evaluate(order, charge, "remorse", insp("new"), line_id="O1-L2")      # no allocation on this line
    assert missing.human_reasons and "allocation is missing" in missing.human_reasons[0] and not missing.unambiguous
    assert tiers.route_tier(policy=missing, risk_score=0.05, risk_unavailable=False, kill_switch=False, rules=V4,
                            claim_reason="remorse", proof_of_delivery=False).tier == 3


def test_a_kept_free_gift_is_deducted_unless_the_gift_came_back(order, charge):
    says("POL-GWP-01", "the gift's stated value (shown at checkout) is deducted from that refund, never below $0.")
    says("POL-GWP-02", "A gift that comes back, in any condition, cancels the deduction.")
    order["lines"][1].update(line_total=200.0, gift_kept_value=25.0)
    charge["captured_amount"] = order["captured_amount"] = 260.0
    line = evaluate(order, charge, "remorse", insp("like_new")).lines[0]
    assert line.gift_deduction == 25.0 and line.max_refundable == 200.0 - 30.0 - 25.0       # $145.00
    order["lines"][1]["gift_kept_value"] = 500.0
    assert evaluate(order, charge, "remorse", insp("like_new")).lines[0].max_refundable == 0.0   # floor
    order["lines"][1].update(gift_kept_value=25.0, gift_returned=True)
    assert evaluate(order, charge, "remorse", insp("like_new")).lines[0].max_refundable == 170.0


def test_an_open_dispute_sends_the_case_to_a_person_and_reversed_money_lowers_the_balance(order, charge):
    says("PAY-CB-01", "If the order has an open bank dispute, no money moves automatically.")
    says("PAY-CB-02", "An amount the bank has taken back counts as a prior refund and lowers the refundable balance")
    p = evaluate(order, {**charge, "bank_dispute_open": True}, "remorse", insp("new"))
    assert p.bank_dispute_open and "open bank dispute" in p.human_reasons[0]
    assert tiers.route_tier(policy=p, risk_score=0.05, risk_unavailable=False, kill_switch=False, rules=V4,
                            claim_reason="remorse", proof_of_delivery=False).tier == 3
    p = evaluate(order, {**charge, "bank_reversed_total": 100.0}, "remorse", insp("new"))
    assert p.order_refundable_balance == 50.0 and p.lines[0].max_refundable == 50.0
    # before v4 the same payload fields are ignored
    old = evaluate(order, {**charge, "bank_dispute_open": True}, "damaged", insp("damaged"), rules=load_policy("v3"))
    assert not old.bank_dispute_open and not old.human_reasons


# ---------------------------------------------------------------- tiers and the always-a-person list

def test_a_manipulation_attempt_rules_out_tier_1_but_is_never_a_denial(order, charge):
    says("ABUSE-SIGNALS", "Rules out Tier 1 (Tier 2 at least); reviewers see a warning; the AI sees only a cleaned "
                          "summary")
    p = evaluate(order, charge, "remorse", {"C1-R1": {"scanned_sku": "APP-0001", "condition": "new"}}, line_id="O1-L1")
    kw = {"policy": p, "risk_score": 0.05, "risk_unavailable": False, "kill_switch": False,
          "claim_reason": "remorse", "proof_of_delivery": False}
    assert tiers.route_tier(rules=V4, **kw).tier == 1
    flagged = tiers.route_tier(rules=V4, manipulation=True, **kw)
    assert flagged.tier == 2 and "FR-03" in flagged.reasons[0]
    assert tiers.route_tier(rules=load_policy("v3"), manipulation=True, **kw).tier == 1     # v3 never had this rule


def test_wrong_item_with_a_matching_sku_always_needs_a_person(order, charge):
    says("ALWAYS-HUMAN", "a `wrong_item` claim's scanned SKU matches the order")
    p = evaluate(order, charge, "wrong_item", insp("new", "ELE-0002"))
    assert p.human_reasons and "scanned SKU matches" in p.human_reasons[0]
    dec = Decision(lines=[LineDecision(return_line_id="C1-R1", resolution="deny", refund_amount=0.0,
                                       disposition="none", denial_reason_code="outside_return_window")])
    stops = tiers.human_required(decision=dec, tier=2, risk_score=0.1, risk_unavailable=False, confidence=0.9,
                                 validation_failed=False, kill_switch=False, budget_exceeded=False, rules=V4,
                                 human_reasons=p.human_reasons)
    assert any("scanned SKU matches" in s for s in stops)
    # a wrong item that really is different is routine
    assert not evaluate(order, charge, "wrong_item", insp("new", "ELE-0099")).human_reasons


def test_the_tier_limits_and_hard_rules_are_the_ones_in_the_always_human_list():
    says("TIER-BASIS", "Tier 1 needs a claim total below $75, risk below 0.2 and no manipulation flag on the note; "
                       "Tier 2 covers a claim total up to $250 and risk up to 0.7.")
    t = V4["tiers"]
    assert (t["tier1_max_amount"], t["tier1_max_risk"], t["tier2_max_amount"], t["tier2_max_risk"]) == (75, 0.2, 250, 0.7)
    assert t["amount_basis"] == "claim_total" and len(V4["always_human"]) == 18


# ---------------------------------------------------------------- confidence and budget

def test_v4_confidence_is_completeness_and_agreement_only_and_needs_a_passing_validation():
    says("CONF-INPUTS", "Confidence is scored only for proposals that pass validation. It combines evidence "
                        "completeness (weight 0.30) and agreement of the second opinions (weight 0.70")
    w = V4["confidence"]["weights"]
    score, parts = confidence.composite_v4(evidence_score=0.8, consistency_score=1.0, validation_passed=True, weights=w)
    assert score == round(0.3 * 0.8 + 0.7 * 1.0, 3) and set(parts) == {"evidence_completeness", "agreement"}
    assert confidence.composite_v4(evidence_score=1.0, consistency_score=1.0, validation_passed=False, weights=w)[0] == 0.0


def test_the_hard_cap_is_015_from_v4_and_the_setting_applies_before(monkeypatch):
    says("ROUTE-01", "a single case that reaches $0.15 goes to a person (BUDGET)")
    assert nodes.cost_cap({"case_id": "C1", "policy_version": "v4.1"}) == 0.15
    assert nodes.cost_cap({"case_id": "C1", "policy_version": "v3"}) == 0.05
    with pytest.raises(budget.BudgetExceeded):
        budget.check(0.14, nodes.cost_cap({"case_id": "C1", "policy_version": "v4.1"}), 0.02)
    budget.check(0.14, 0.15, 0.005)          # still inside the cap


# ---------------------------------------------------------------- the engine result carries the new facts

def test_policy_result_round_trips_with_the_v4_fields(order, charge):
    p = evaluate(order, {**charge, "bank_dispute_open": True}, "remorse", insp("new"))
    again = PolicyResult.model_validate(p.model_dump(mode="json"))
    assert again.human_reasons == p.human_reasons and again.bank_dispute_open


# ---------------------------------------------------------------- shipping, note mismatch, loop limits, transit limit

def test_original_shipping_comes_back_in_proportion_for_merchant_or_carrier_fault_only(order, charge):
    says("POL-SHIP", "original shipping is refunded in proportion to the returned lines' share of the order value")
    order["shipping"] = 15.0                                   # on a $150 order: the $90 line is 60% of it
    charge["captured_amount"] = order["captured_amount"] = 165.0
    merchant = evaluate(order, charge, "not_as_described", insp("new")).lines[0]
    assert merchant.shipping_refund == 9.0 and merchant.max_refundable == 99.0          # $90 + $9, fee waived
    carrier = evaluate(order, charge, "carrier_damage", insp("damaged")).lines[0]
    assert carrier.shipping_refund == 9.0 and carrier.max_refundable == 99.0
    buyer = evaluate(order, charge, "remorse", insp("new")).lines[0]
    assert buyer.shipping_refund == 0.0 and buyer.max_refundable == 76.5                # $90 - 15% fee, no shipping
    before_v4 = evaluate(order, charge, "damaged", insp("damaged"), rules=load_policy("v3")).lines[0]
    assert before_v4.shipping_refund == 0.0 and before_v4.max_refundable == 90.0
    # an unconfirmed claim pays the policy amount, which is not topped up with shipping
    assert evaluate(order, charge, "defect_doa", insp("like_new")).lines[0].partial_refund_amount == 76.5


def test_a_note_that_disagrees_with_the_reason_picked_is_conflicting_evidence():
    says("RC-MAP-01", "if the code picked and the note disagree, the case is treated as conflicting evidence")
    assert engine.note_mismatch(V4, "remorse", "defect_doa") and "RC-MAP-01" in engine.note_mismatch(V4, "remorse", "defect_doa")
    assert engine.note_mismatch(V4, "damaged", "defect_doa") is None                    # the legacy alias is the same code
    assert engine.note_mismatch(V4, "late_return", "remorse") is None
    assert engine.note_mismatch(load_policy("v3"), "remorse", "defect_doa") is None     # not a v3 rule


def test_external_calls_retry_three_times_after_1_4_and_16_seconds_from_v4():
    says("LOOP-LIMITS", "A connected system that fails is retried up to 3 times, after 1, 4 and 16 seconds")
    from returnguard.tools.clients import retry_plan
    tries, wait = retry_plan()
    assert tries == 4
    class _S:
        def __init__(self, n): self.attempt_number = n          # noqa: E704
    assert [wait(_S(n)) for n in (1, 2, 3)] == [1, 4, 16]


def test_a_claim_waits_30_minutes_for_the_order_lock_then_a_person_decides():
    says("LOOP-LIMITS", "A second claim on an order waits up to 30 minutes for the order lock (LOCK-ORDER), then a "
                        "person decides.")
    from datetime import timedelta
    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    assert not nodes.lock_wait_exceeded(V4, t0.isoformat(), t0 + timedelta(minutes=29, seconds=59))
    assert nodes.lock_wait_exceeded(V4, t0.isoformat(), t0 + timedelta(minutes=30))
    assert not nodes.lock_wait_exceeded(load_policy("v3"), t0.isoformat(), t0 + timedelta(days=2))
    assert not nodes.lock_wait_exceeded(V4, None, t0)


def test_the_carrier_scan_stops_the_14_day_clock_and_starts_the_30_day_transit_limit():
    says("TRANSIT-LIMIT", "The clock stops at the carrier acceptance scan.")
    says("TRANSIT-LIMIT", "If the parcel is lost, or has not reached the warehouse 30 days after the acceptance scan, "
                          "a person decides; it is never denied automatically")
    from datetime import timedelta

    from returnguard.scheduler import park_action
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    act = lambda days, accepted=None, rules=V4: park_action(
        rules, parked_at=t0, accepted_at=None if accepted is None else t0 + timedelta(days=accepted),
        now=t0 + timedelta(days=days))
    assert act(13) is None and act(14) == "timeout"                    # never scanned: deny item_not_returned
    assert act(20, accepted=5) is None                                  # scanned on day 5: no denial, even after day 14
    assert act(34, accepted=5) is None and act(35, accepted=5) == "transit_limit"
    assert act(14, accepted=5, rules=load_policy("v3")) == "timeout"   # v3 ignores the scan


# ---------------------------------------------------------------- the graph's routing and the mock systems' data

def test_the_graph_routes_lost_parcels_late_lock_waits_and_customer_questions_to_the_right_node():
    from returnguard.graph import build
    assert build.after_park({"park_result": "timeout"}) == "close_not_received"
    assert build.after_park({"park_result": "received"}) == "gather_context"
    assert build.after_park({"park_result": "transit_limit"}) == build.after_park({"park_result": "lost"}) == "risk_score"
    assert build.after_lock({"lock_acquired": False, "fatal": "waited too long"}) == "prepare_case_file"
    assert build.after_lock({"lock_acquired": True}) == "gather_context"
    assert build.after_review({"awaiting_info": True}) == "await_customer"
    assert build.after_review({"review_errors": ["x"]}) == "hitl_review"
    assert build.build_graph() is not None                      # every node and edge above exists


def test_a_lost_or_overdue_parcel_is_tier_3_whatever_the_amount_and_risk(order, charge, monkeypatch):
    import asyncio

    from returnguard import db

    async def no_kill_switch():
        return False

    async def nothing(*a, **k):
        return None

    for name, fn in (("kill_switch_on", no_kill_switch), ("set_case", nothing), ("audit", nothing)):
        monkeypatch.setattr(db, name, fn)       # no database in this test
    state = {"case_id": "C1", "claim": {"reason": "remorse"}, "order": order, "park_result": "lost",
             "policy_version": "v4.1", "risk_score": 0.05,
             "policy": evaluate(order, charge, "remorse", insp("new")).model_dump(mode="json")}
    out = asyncio.run(nodes.tier_router(state))
    assert out["tier"] == 3 and "TRANSIT-LIMIT" in out["escalation_reasons"][0]


def test_the_mock_store_and_payments_pass_through_the_v4_fields():
    from fastapi.testclient import TestClient

    from returnguard.mocks import app as mocks
    client = TestClient(mocks.app, headers={"Authorization": f"Bearer {mocks.READ_KEY}"})
    oid = next(iter(mocks.S.orders))
    base_order, base_charge = client.get(f"/store/orders/{oid}").json(), client.get(f"/payments/charges/{oid}").json()
    assert "shipping" in base_order and base_charge["bank_dispute_open"] is False
    assert "discount_total" not in base_order and "allocated_total" not in base_order["lines"][0]
    mocks.S.orders[oid]["discount_total"] = "20.00"
    mocks.S.lines[oid][0].update(allocated_total="12.50", gift_kept_value="5", gift_returned="false")
    mocks.S.payments[oid] += [{"payment_event_id": "D1", "order_id": oid, "type": "dispute_open", "amount": "0", "at": "2026-12-01"},
                              {"payment_event_id": "D2", "order_id": oid, "type": "chargeback_reversal", "amount": "7.25",
                               "at": "2026-12-02"}]
    try:
        order = client.get(f"/store/orders/{oid}").json()
        charge = client.get(f"/payments/charges/{oid}").json()
        assert order["discount_total"] == 20.0 and order["lines"][0]["allocated_total"] == 12.5
        assert order["lines"][0]["gift_kept_value"] == 5.0 and order["lines"][0]["gift_returned"] is False
        assert charge["bank_dispute_open"] is True and charge["bank_reversed_total"] == 7.25
        mocks.S.payments[oid].append({"payment_event_id": "D3", "order_id": oid, "type": "dispute_closed", "amount": "0",
                                      "at": "2026-12-03"})
        assert client.get(f"/payments/charges/{oid}").json()["bank_dispute_open"] is False     # the latest event wins
    finally:
        for key in ("discount_total",):
            mocks.S.orders[oid].pop(key, None)
        for key in ("allocated_total", "gift_kept_value", "gift_returned"):
            mocks.S.lines[oid][0].pop(key, None)
        mocks.S.payments[oid] = [p for p in mocks.S.payments[oid] if not p["payment_event_id"].startswith("D")]


def test_the_retry_waits_scale_for_fault_injection_runs(monkeypatch):
    from returnguard.config import get_settings
    from returnguard.tools.clients import retry_plan

    class _S:
        def __init__(self, n): self.attempt_number = n          # noqa: E704
    monkeypatch.setenv("RETRY_BACKOFF_SCALE", "0.05")
    get_settings.cache_clear()
    try:
        tries, wait = retry_plan()
        assert tries == 4 and [wait(_S(n)) for n in (1, 2, 3)] == pytest.approx([0.05, 0.2, 0.8])
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


# ---------------------------------------------------------------- the v4.1 scenario pack (data/v4_scenarios)

def test_the_handbook_scenarios_come_out_as_worked_by_hand():
    """Discount allocation, kept gifts, disputes, shipping and unconfirmed defects end to end, against answers worked
    out by hand from the handbook's examples (scripts/make_v4_scenarios.py), not by the policy engine."""
    import json
    from pathlib import Path

    from evals.offline import ROOT, Fixtures, load_claims, run_case
    pack = Path(ROOT / "data" / "v4_scenarios")
    fx, claims = Fixtures(pack), load_claims(str(pack))
    labels = [json.loads(x) for x in (pack / "truth" / "golden.jsonl").read_text().splitlines()]
    assert len(labels) == 8
    for lab in labels:
        res = run_case(fx, claims[lab["case_id"]], V4, False)
        assert res["decision"]["total_refund"] == pytest.approx(lab["expected_total_refund"], abs=0.005), lab["case_id"]
        assert res["tier"] == lab["expected_tier"], lab["case_id"]
        assert (res["route"] == "human") == lab["must_escalate"], lab["case_id"]
        assert not res["validation_errors"], lab["case_id"]
