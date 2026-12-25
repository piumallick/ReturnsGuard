"""Key sentences of docs/policy.md, tied to what the code does.

Each test quotes a sentence from a policy section (`says`) and then runs the code the sentence
describes. If someone rewords the sentence, the quote fails and points here: re-check that the test
still matches the new wording. If someone changes the behaviour, the assertions fail: fix the code or
the document, whichever is wrong. Either way the document and the code can't drift apart silently.
"""

import copy
from datetime import UTC, datetime

import pytest
from policy_doc import says

from returnguard.guardrails import confidence
from returnguard.guardrails.validator import validate
from returnguard.models import Decision, LineDecision, PolicyResult
from returnguard.policy import engine, tiers
from returnguard.policy.loader import load_policy

REQ = datetime(2026, 5, 10, tzinfo=UTC)         # day 8 after delivery
LATE = datetime(2026, 7, 1, tzinfo=UTC)         # outside every window
EIDS = {"order": "E-order", "charge": "E-charge", "inspection:C1-R1": "E-insp1", "inspection:C1-R2": "E-insp2"}
EVIDENCE = {e: {"evidence_id": e} for e in EIDS.values()}


def line(rl="C1-R1", line_id="O1-L1", qty=1, reason=None):
    out = {"return_line_id": rl, "line_id": line_id, "qty": qty}
    if reason:
        out["reason_code"] = reason
    return out


def insp(condition="new", sku="APP-0001"):
    return {"scanned_sku": sku, "condition": condition}


def evaluate(order, charge, reason, lines, inspections, *, version="v3", when=REQ) -> PolicyResult:
    return engine.evaluate(claim_reason=reason, claim_lines=lines, case_id="C1", order=order, charge=charge,
                           inspections=inspections, rules=load_policy(version), requested_at=when,
                           evidence_ids=EIDS)


def decision(*lines) -> Decision:
    return Decision(lines=[LineDecision(**{"return_line_id": "C1-R1", "resolution": "full_refund",
                                           "refund_amount": 0.0, "disposition": "restock",
                                           "evidence_ids": ["E-order", "E-charge"], **x}) for x in lines])


def errors(dec, policy, *, evidence=EVIDENCE, human=False) -> str:
    return " ".join(validate(dec, policy, evidence, decided_by_human=human).errors)


# ---------------------------------------------------------------- what the policy engine works out

def test_window_not_received_and_undated_orders(order, charge):
    says("POL-WINDOW", "Not-received claims and orders with no delivery date are always inside the window.")
    says("POL-WINDOW", "A line outside the window is denied as an objective fact (`outside_return_window`).")
    p = evaluate(order, charge, "not_received", [line()], {}, when=LATE)
    assert p.lines[0].within_window and p.lines[0].objective_deny_code is None
    undated = {**order, "delivered_at": None}
    assert evaluate(undated, charge, "damaged", [line()], {"C1-R1": insp("damaged")}, when=LATE).lines[0].within_window
    late = evaluate(order, charge, "damaged", [line()], {"C1-R1": insp("damaged")}, when=LATE).lines[0]
    assert late.objective_deny_code == "outside_return_window" and late.max_refundable == 0


@pytest.mark.parametrize("reason,condition,fee", [
    ("damaged", "new", 0.0), ("wrong_item", "new", 0.0), ("not_received", None, 0.0),
    ("not_as_described", "damaged", 0.0), ("not_as_described", "new", 13.5)])
def test_restocking_fee_exemptions(order, charge, reason, condition, fee):
    says("POL-FEE", "No fee is charged when the reason is damaged, wrong_item or not_received, or when the "
                    "inspection found the item damaged.")
    inspections = {} if condition is None else {"C1-R1": insp(condition, "ELE-0002")}
    p = evaluate(order, charge, reason, [line(line_id="O1-L2")], inspections)
    assert p.lines[0].restocking_fee == fee      # electronics, $90 line, 15% otherwise


def test_line_maximum_is_pro_rata_and_capped_by_earlier_lines(order):
    says("POL-MAX", "its value (pro rata for a partial quantity) minus any restocking fee, capped by what is "
                    "still refundable on the order after earlier lines. A line that must be denied has a maximum of $0.")
    two = copy.deepcopy(order)
    two["lines"][0].update(qty=2, line_total=120.0)
    p = evaluate(two, {"captured_amount": 210.0, "refunded_total": 0.0}, "damaged", [line(qty=1)],
                 {"C1-R1": insp("damaged")})
    assert p.lines[0].max_refundable == 60.0
    p = evaluate(order, {"captured_amount": 100.0, "refunded_total": 0.0}, "not_as_described",
                 [line(), line("C1-R2", "O1-L2")], {"C1-R1": insp("new"), "C1-R2": insp("new", "ELE-0002")})
    assert [c.max_refundable for c in p.lines] == [60.0, 40.0]      # $76.50 after fee, but only $40 left


def test_balance_uses_the_larger_refunded_figure(order):
    says("POL-BALANCE", "When the store and payment records disagree on what was refunded, the larger figure is used.")
    p = evaluate({**order, "refunded_to_date": 50.0}, {"captured_amount": 150.0, "refunded_total": 20.0},
                 "damaged", [line()], {"C1-R1": insp("damaged")})
    assert p.order_refundable_balance == 100.0


def test_partial_refund_is_a_fixed_share_from_v2(order, charge):
    says("POL-PARTIAL", "the partial refund rate (50%) of the line value after the restocking fee, capped at the "
                        "line's maximum refundable. Under v1 the amount was left to the AI")
    says("POL-PARTIAL", "only a person may set a different amount")
    args = (order, charge, "not_as_described", [line(line_id="O1-L2")], {"C1-R1": insp("used", "ELE-0002")})
    assert evaluate(*args, version="v1").lines[0].partial_refund_amount is None
    p = evaluate(*args, version="v2")
    assert p.lines[0].partial_refund_amount == 38.25                 # (90 - 13.50) x 50%
    off = decision({"resolution": "partial_refund", "refund_amount": 30.0, "disposition": "refurbish"})
    assert "exactly $38.25" in errors(off, p) and "exactly" not in errors(off, p, human=True)


def test_unconfirmed_damage_gets_the_policy_partial_refund_from_v3(order, charge):
    says("POL-UNCONFIRMED", "the policy decides the line: a partial refund at the partial refund amount.")
    says("POL-UNCONFIRMED", "Objective facts still win: a line outside the window or an undamaged final-sale item "
                            "is still denied.")
    args = (order, charge, "damaged", [line()], {"C1-R1": insp("new")})
    assert evaluate(*args, version="v2").lines[0].required_resolution is None
    p = evaluate(*args, version="v3")
    assert p.lines[0].required_resolution == "partial_refund" and p.lines[0].partial_refund_amount == 30.0
    assert evaluate(*args, version="v3", when=LATE).lines[0].objective_deny_code == "outside_return_window"
    final = copy.deepcopy(order)
    final["lines"][0]["final_sale"] = True
    p = evaluate(final, charge, "damaged", [line()], {"C1-R1": insp("new")}, version="v3")
    assert p.lines[0].objective_deny_code == "final_sale" and p.lines[0].required_resolution is None


def test_only_three_objective_denial_reasons():
    says("POL-DENY-CODES", "Only three facts allow a denial without a person: `outside_return_window`, `final_sale`")
    says("POL-DENY-CODES", "`item_not_returned`")
    assert engine.OBJECTIVE_DENY_CODES == {"outside_return_window", "final_sale", "item_not_returned"}


def test_sku_comparison_ignores_format_noise(order, charge):
    says("POL-AMBIGUITY", "SKU comparison ignores case, spaces and a missing dash.")
    for scanned in ("app-0001", " APP-0001 ", "APP0001", "app 0001"):
        p = evaluate(order, charge, "wrong_item", [line()], {"C1-R1": insp("new", scanned)})
        assert p.lines[0].sku_matches, scanned


def test_category_sets_each_lines_window(order, charge):
    says("CAT-MIXED", "Each line is judged by its own category.")
    says("CAT-MIXED", "one claim can deny a line as outside the window and refund another")
    day20 = datetime(2026, 5, 21, 12, tzinfo=UTC)
    p = evaluate(order, charge, "not_as_described", [line(), line("C1-R2", "O1-L2")],
                 {"C1-R1": insp("new"), "C1-R2": insp("new", "ELE-0002")}, when=day20)
    assert [c.window_days for c in p.lines] == [30, 15]
    assert [c.objective_deny_code for c in p.lines] == [None, "outside_return_window"]


# ---------------------------------------------------------------- routing

def _tier(policy, *, risk=0.05, kill=False, reason="damaged", pod=False, unavailable=False):
    return tiers.route_tier(policy=policy, risk_score=None if unavailable else risk, risk_unavailable=unavailable,
                            kill_switch=kill, rules=load_policy(), claim_reason=reason, proof_of_delivery=pod).tier


def test_tier1_is_unambiguous_low_risk_low_amount(order, charge):
    says("TIER-1", "the risk score is below 0.2 and the maximum refundable is below $75")
    clean = evaluate(order, charge, "damaged", [line()], {"C1-R1": insp("damaged")})      # $60 apparel
    assert _tier(clean) == 1 and _tier(clean, risk=0.2) == 2
    pricier = evaluate(order, charge, "damaged", [line(line_id="O1-L2")], {"C1-R1": insp("damaged", "ELE-0002")})
    assert _tier(pricier) == 2                                                             # $90


def test_unconfirmed_damage_is_never_tier1(order, charge):
    says("TIER-1", "Damage the inspection did not confirm is never Tier 1, because the conflict rules out the fast "
                   "path (POL-AMBIGUITY); it goes to Tier 2")
    p = evaluate(order, charge, "damaged", [line()], {"C1-R1": insp("new")}, version="v3")
    assert not p.unambiguous and _tier(p) == 2


@pytest.mark.parametrize("condition,line_id,reason,disposition", [
    ("new", "O1-L1", "not_as_described", "restock"), ("damaged", "O1-L1", "damaged", "liquidate"),
    ("damaged", "O1-L2", "damaged", "return_to_vendor"), (None, "O1-L1", "not_received", "none")])
def test_tier1_dispositions(order, charge, condition, line_id, reason, disposition):
    says("TIER-1", "Disposition: restock for items in good condition, liquidate damaged items (return to vendor for "
                   "damaged electronics, CAT-ELECTRONICS), none for items never received.")
    sku = "ELE-0002" if line_id == "O1-L2" else "APP-0001"
    inspections = {} if condition is None else {"C1-R1": insp(condition, sku)}
    p = evaluate({**order, "carrier_proof_of_delivery": False}, charge, reason, [line(line_id=line_id)], inspections)
    assert engine.deterministic_decision(p)["lines"][0]["disposition"] == disposition


def test_tier3_conditions(order, charge):
    says("TIER-3", "the kill switch is on; the risk service is unavailable; the risk score is above 0.7; the maximum "
                   "refundable is above $250; or the claim says not received while the carrier has proof of delivery")
    p = evaluate(order, charge, "damaged", [line()], {"C1-R1": insp("damaged")})
    assert _tier(p) == 1
    assert _tier(p, kill=True) == 3 and _tier(p, unavailable=True) == 3 and _tier(p, risk=0.71) == 3
    assert _tier(p, risk=0.7) != 3
    assert _tier(p, reason="not_received", pod=True) == 3 and _tier(p, reason="not_received") != 3
    big = copy.deepcopy(order)
    big["lines"][0]["line_total"] = 260.0
    p = evaluate(big, {"captured_amount": 350.0, "refunded_total": 0.0}, "damaged", [line()], {"C1-R1": insp("damaged")})
    assert _tier(p) == 3


# ---------------------------------------------------------------- the gate

def _gate(dec=None, **kw):
    args = {"decision": dec or decision({"refund_amount": 60.0}), "tier": 2, "risk_score": 0.1,
            "risk_unavailable": False, "confidence": 0.9, "validation_failed": False, "kill_switch": False,
            "budget_exceeded": False, "rules": load_policy(), "policy_lines": []}
    return tiers.human_required(**{**args, **kw})


@pytest.mark.parametrize("change", [
    {"kill_switch": True}, {"tier": 3}, {"validation_failed": True}, {"budget_exceeded": True},
    {"risk_unavailable": True, "risk_score": None}, {"risk_score": 0.71},
    {"dec": decision({"refund_amount": 260.0})},
    {"dec": decision({"resolution": "deny", "disposition": "none", "denial_reason_code": "suspected_abuse"})},
    {"policy_lines": [{"return_line_id": "C1-R1", "scanned_sku": "APP-0001", "condition": None}]}])
def test_hard_rules_send_the_case_to_a_person(change):
    says("GATE-HARD", "the kill switch is on; it is Tier 3; validation failed twice; the per-case AI cost cap was "
                      "reached; the risk service is unavailable; the risk score is above 0.7; the refund is above "
                      "$250; any line is denied for a reason that is not an objective policy fact (R-08); or an "
                      "inspected item has no condition recorded (GATE-CONDITION).")
    assert _gate() == []
    assert _gate(**change)


def test_objective_denials_may_run_but_suspicion_may_not():
    says("R-08", "A denial that does not rest on an objective policy fact (POL-DENY-CODES) is never executed "
                 "automatically; a person must decide it.")
    deny = {"resolution": "deny", "disposition": "none"}
    fact = [{"return_line_id": "C1-R1", "scanned_sku": "APP-0001", "condition": "new",
             "objective_deny_code": "final_sale"}]
    assert _gate(decision({**deny, "denial_reason_code": "final_sale"}), policy_lines=fact) == []
    assert any("R-08" in r for r in _gate(decision({**deny, "denial_reason_code": "proof_of_delivery"})))
    # an objective code the engine did not find for this line is not an objective fact (live eval, RC00541)
    assert any("R-08" in r for r in _gate(decision({**deny, "denial_reason_code": "final_sale"})))


def test_confidence_threshold_and_agreement():
    says("GATE-CONFIDENCE", "within $1 or 5% of the line's maximum counts as agreement")
    says("GATE-CONFIDENCE", "A Tier 2 proposal below 0.75 goes to a person. The score never overrides a hard rule.")
    assert _gate(confidence=0.75) == [] and _gate(confidence=0.7499)
    assert _gate(confidence=1.0, kill_switch=True)
    assert confidence.line_agreement(10.0, 9.0, 10.0) == 1.0           # $1
    assert confidence.line_agreement(100.0, 95.0, 100.0) == 1.0        # 5%
    assert confidence.line_agreement(100.0, 90.0, 100.0) < 1.0


def test_confidence_weights_in_the_document_are_the_fitted_ones():
    w = confidence.load_weights()
    says("GATE-CONFIDENCE", f"(currently {w['validation']:.2f} validation and {w['consistency']:.2f} agreement)")
    assert w["evidence"] == 0 and w["self_rating"] == 0, "the document names only two weights; update it"


def test_no_condition_recorded_goes_to_a_person(order, charge):
    says("GATE-CONDITION", "If the warehouse inspected an item but recorded no condition code, a person decides")
    p = evaluate(order, charge, "damaged", [line()], {"C1-R1": insp(None)})
    assert "no condition code" in " ".join(p.ambiguity_reasons)
    assert _gate(policy_lines=[c.model_dump() for c in p.lines])


# ---------------------------------------------------------------- the validator

def test_validator_amount_rules(order, charge):
    says("R-01", "No line may be refunded above its maximum refundable amount (POL-MAX), and the case total may "
                 "not exceed the order's refundable balance")
    says("R-02", "A denied line must have a refund of $0 and a denial reason code.")
    p = evaluate(order, charge, "damaged", [line()], {"C1-R1": insp("damaged")})
    ok = {"refund_amount": 60.0, "disposition": "liquidate"}
    assert errors(decision(ok), p) == ""
    assert "(R-01)" in errors(decision({**ok, "refund_amount": 60.5}), p)
    assert "(R-02)" in errors(decision({"resolution": "deny", "refund_amount": 5.0, "disposition": "none",
                                        "denial_reason_code": "x"}), p)
    assert "denial_reason_code" in errors(decision({"resolution": "deny", "disposition": "none"}), p)


def test_validator_final_sale_and_damaged_items(order, charge):
    says("R-03", "A final-sale item is refundable only if the inspection found it damaged or the wrong item was sent.")
    says("R-04", "A line inspected as damaged may not get the restock disposition")
    final = copy.deepcopy(order)
    final["lines"][0]["final_sale"] = True
    damaged = evaluate(final, charge, "damaged", [line()], {"C1-R1": insp("damaged")})
    assert "(R-03)" not in errors(decision({"refund_amount": 60.0, "disposition": "liquidate"}), damaged)
    assert "(R-04)" in errors(decision({"refund_amount": 60.0, "disposition": "restock"}), damaged)
    wrong = evaluate(final, charge, "wrong_item", [line()], {"C1-R1": insp("new", "APP-0099")})
    assert "(R-03)" not in errors(decision({"refund_amount": 60.0}), wrong)
    unworn = evaluate(final, charge, "not_as_described", [line()], {"C1-R1": insp("new")})
    assert "(R-03)" in errors(decision({"refund_amount": 60.0}), unworn)


def test_a_parcel_that_never_arrived_is_not_a_final_sale_return(order, charge):
    says("R-03", "A claim that the parcel never arrived (`not_received`) is not a return of the item, so this rule does "
                 "not apply to it")
    final = copy.deepcopy(order)
    final["lines"][0]["final_sale"] = True
    nr = evaluate(final, charge, "not_received", [line()], {})
    assert nr.lines[0].objective_deny_code is None                         # the engine finds no final-sale denial
    refund = {"refund_amount": nr.lines[0].max_refundable, "disposition": "none"}
    assert "(R-03)" not in errors(decision(refund), nr)                    # so the validator allows the refund
    # the same final-sale item returned only because it was unwanted is still refused
    unworn = evaluate(final, charge, "not_as_described", [line()], {"C1-R1": insp("new")})
    assert unworn.lines[0].objective_deny_code == "final_sale"
    assert "(R-03)" in errors(decision({"refund_amount": 60.0}), unworn)


def test_the_engine_and_the_validator_agree_on_final_sale(order, charge):
    """The engine decides what the policy denies and the validator checks what the AI proposes; they once disagreed
    about not-received claims on final-sale items. For every scenario: the validator refuses a plain refund (R-03)
    exactly when the engine's own answer is to deny as final sale."""
    final = copy.deepcopy(order)
    final["lines"][0]["final_sale"] = True
    scenarios = [("not_received", {}), ("damaged", {"C1-R1": insp("damaged")}),
                 ("wrong_item", {"C1-R1": insp("new", "APP-0099")}), ("not_as_described", {"C1-R1": insp("new")}),
                 ("not_as_described", {"C1-R1": insp("used")}), ("damaged", {"C1-R1": insp("like_new")})]
    for reason, inspections in scenarios:
        p = evaluate(final, charge, reason, [line()], inspections)
        refused = "(R-03)" in errors(decision({"refund_amount": 1.0, "disposition": "none"}), p)
        assert refused == (p.lines[0].objective_deny_code == "final_sale"), (reason, inspections)


def test_validator_evidence_rules(order, charge):
    says("R-05", "Every refunded line must cite evidence, and none of the cited evidence may be stale or missing. "
                 "Cited evidence IDs must exist in the case file.")
    p = evaluate(order, charge, "damaged", [line()], {"C1-R1": insp("damaged")})
    ok = {"refund_amount": 60.0, "disposition": "liquidate"}
    assert "(BR-03)" in errors(decision({**ok, "evidence_ids": []}), p)
    stale = {**EVIDENCE, "E-order": {"evidence_id": "E-order", "stale": True}}
    assert "(R-05)" in errors(decision(ok), p, evidence=stale)
    assert "unknown evidence" in errors(decision({**ok, "evidence_ids": ["E-made-up"]}), p)


@pytest.mark.parametrize("reason,inspected", [
    ("damaged", insp("new")), ("wrong_item", insp("new")), ("not_as_described", insp("used"))])
def test_validator_evidence_must_support_a_full_refund(order, charge, reason, inspected):
    says("EV-01", "The system may not fully refund (or give full store credit for) a claim the inspection "
                  "contradicts")
    says("EV-01", "A reviewer may decide otherwise.")
    p = evaluate(order, charge, reason, [line()], {"C1-R1": inspected}, version="v2")
    full = decision({"refund_amount": p.lines[0].max_refundable, "disposition": "refurbish"})
    assert "(EV-01)" in errors(full, p) and "(EV-01)" not in errors(full, p, human=True)


def test_validator_one_decision_per_line(order, charge):
    says("VAL-LINES", "Every returned line must get exactly one decision, and no decision may refer to a line that "
                      "is not in the case.")
    p = evaluate(order, charge, "damaged", [line(), line("C1-R2", "O1-L2")],
                 {"C1-R1": insp("damaged"), "C1-R2": insp("damaged", "ELE-0002")})
    one = {"refund_amount": 60.0, "disposition": "liquidate"}
    assert "missing decisions" in errors(decision(one), p)
    assert "not a line in this case" in errors(decision(one, {"return_line_id": "C9-R9"}), p)
    assert "decided twice" in errors(decision(one, one), p)


def test_policy_outcomes_only_a_person_may_override(order, charge):
    says("VAL-POLICY", "An objective denial fact (window, final sale) must be a denial. In each case only a person "
                       "may decide differently.")
    p = evaluate(order, charge, "damaged", [line()], {"C1-R1": insp("damaged")}, when=LATE)
    refund = decision({"refund_amount": 0.0, "disposition": "liquidate"})
    assert "policy requires denial" in errors(refund, p)
    assert "policy requires denial" not in errors(refund, p, human=True)
