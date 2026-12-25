"""LLM-as-a-judge for explanations: anchoring, the amount check, planted errors, agreement, inputs."""

import asyncio
import dataclasses
import random

from evals import judge as j
from returnguard.config import get_settings
from returnguard.llm.router import LLMRouter

CASE_FILE = {
    "summary": "Customer says the zipper was cracked; inspection found the item like new. Escalated for "
               "an abuse check. Proposed partial refund of $45.71 of $91.42 refundable.",
    "proposal": {"overall_rationale": "Inspection did not confirm damage; policy requires $45.71.",
                 "lines": [{"return_line_id": "abu2__RC1-R1", "resolution": "partial_refund",
                            "refund_amount": 45.71, "rationale": "Like new on inspection.",
                            "disposition": "refurbish"}]},
    "policy": {"lines": [{"return_line_id": "abu2__RC1-R1", "category": "apparel", "line_total": 91.42,
                          "condition": "like_new", "max_refundable": 91.42, "partial_refund_amount": 45.71,
                          "reason_code": "damaged"}],
               "total_max_refundable": 91.42, "order_refundable_balance": 91.42},
    "intake_facts": {"claimed_issue": "damaged", "sanitized_summary": "The zipper was cracked."},
    "escalation_reasons": ["abuse investigation: possible wardrobing"],
    "risk": {"score": 0.5, "reasons": []},
}
EVIDENCE = {"e1": {"source": "inspection", "payload": {"return_line_id": "abu2__RC1-R1", "notes": "opened, tags attached"}},
            "e2": {"source": "order", "payload": {"delivered_at": "2026-01-01", "carrier_proof_of_delivery": True}}}


def test_inputs_strip_the_eval_prefix_and_label_the_customer_claim():
    f = j.facts_for(CASE_FILE, EVIDENCE, "abu2__")
    t = j.texts_for(CASE_FILE, "abu2__")
    assert "abu2__" not in str(f) + str(t)
    assert f["lines"][0]["inspection_notes"] == "opened, tags attached"
    assert f["customer_says_unverified"] == "The zipper was cracked."
    assert f["proposal"]["total_refund"] == 45.71 and "RC1-R1: Like new" in t["rationale"]


def test_issues_must_quote_the_text_and_critical_needs_one():
    g = j.Grade(faithfulness=2, consistency=5, completeness=4, clarity=4, critical_error=True,
                issues=[j.Issue(quote="refund of $99", kind="wrong_amount", problem="x")])
    kept, dropped = j.anchored(g, CASE_FILE["summary"])
    assert dropped == 1 and kept.issues == [] and kept.critical_error is False
    g2 = g.model_copy(update={"issues": [j.Issue(quote="partial  refund of $45.71", kind="wrong_amount", problem="x"),
                                         j.Issue(quote="", kind="missing_key_fact", problem="no window")]})
    kept, dropped = j.anchored(g2, CASE_FILE["summary"])
    assert dropped == 0 and len(kept.issues) == 2 and kept.critical_error   # whitespace-insensitive match


def test_code_amount_check_knows_the_facts():
    f = j.facts_for(CASE_FILE, EVIDENCE, "abu2__")
    assert j.unknown_amounts(CASE_FILE["summary"], f) == []
    assert j.unknown_amounts("Refund $50.00 now.", f) == ["$50.00"]


def test_perturbations_plant_a_detectable_error_of_every_kind():
    f = j.facts_for(CASE_FILE, EVIDENCE, "abu2__")
    kinds = {k: (t, what) for k, t, what in j.perturbations(CASE_FILE["summary"], f, random.Random(1))}
    assert set(kinds) == {"amount", "condition", "invented"}
    assert j.unknown_amounts(kinds["amount"][0], f)
    assert "damaged" in kinds["condition"][0].split("found the item")[1]
    assert kinds["invented"][0].endswith("no record of delivering this order.")
    rng = random.Random(3)
    picked = {j.perturb(CASE_FILE["summary"], f, rng)[1].split(" ")[0] for _ in range(30)}
    assert picked == {"amount", "condition", "invented:"}
    assert j.perturb("Nothing.", {"order": {"carrier_proof_of_delivery": False}}, random.Random(1)) is None


def test_fake_judge_round_trip_flags_a_planted_amount():
    router = LLMRouter(dataclasses.replace(get_settings(), llm_mode="fake"))
    f, t = j.facts_for(CASE_FILE, EVIDENCE, "abu2__"), j.texts_for(CASE_FILE, "abu2__")
    clean = asyncio.run(j.judge_one(router, f, t))
    assert clean["summary"]["critical_error"] is False
    bad = asyncio.run(j.judge_one(router, f, {**t, "summary": t["summary"].replace("$45.71", "$63.17")}))
    assert bad["summary"]["critical_error"] and bad["summary"]["code_unknown_amounts"] == ["$63.17"]
    s = j.summarize([{"case_id": "a", **clean}, {"case_id": "b", **bad}])
    assert s["summary"]["critical_error_rate"] == 0.5
    assert s["summary"]["code_amount_flags"] == 1 and s["summary"]["code_amount_flags_also_flagged_by_judge"] == 1


def test_agreement_counts_exact_and_near():
    def rec(f, crit):
        return {"summary": {"faithfulness": f, "consistency": 5, "completeness": 4, "clarity": 4,
                            "critical_error": crit}}
    a = [rec(5, False), rec(2, True), rec(4, False)]
    b = [rec(4, False), rec(2, True), rec(1, True)]
    out = j.agreement(a, b)
    assert out["pairs"] == 3
    assert out["faithfulness"] == {"exact": 0.333, "within_1": 0.667}
    assert out["critical_error"]["exact"] == 0.667
