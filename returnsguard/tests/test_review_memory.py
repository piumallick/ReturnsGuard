"""Reviewer-correction memory: classifying corrections, building patterns, and keeping it away from the AI."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from returnguard import review_memory as rm

SRC = Path(__file__).resolve().parents[1] / "src" / "returnguard"


def _lines(*items):
    return [{"return_line_id": f"C1-R{i}", "resolution": res, "refund_amount": amt}
            for i, (res, amt) in enumerate(items, start=1)]


def test_summary_uses_the_decision_resolution_rules():
    assert rm.summarize(_lines(("deny", 0)))["resolution"] == "deny"
    assert rm.summarize(_lines(("full_refund", 40), ("deny", 0)))["resolution"] == "partial_refund"
    s = rm.summarize(_lines(("full_refund", 40.004), ("full_refund", 10)))
    assert s["resolution"] == "full_refund" and s["total_refund"] == 50.0
    assert rm.summarize([]) is None


def test_each_kind_of_correction_is_named():
    ai = rm.summarize(_lines(("partial_refund", 30)))
    cases = {"none": _lines(("partial_refund", 30)), "to_deny": _lines(("deny", 0)),
             "amount_down": _lines(("partial_refund", 20)), "amount_up": _lines(("partial_refund", 45)),
             "resolution": _lines(("full_refund", 30))}
    for kind, human in cases.items():
        assert rm.classify(ai, rm.summarize(human)) == (kind != "none", kind)
    assert rm.classify(rm.summarize(_lines(("deny", 0))), ai) == (True, "from_deny")
    assert rm.classify(None, ai) == (True, "no_proposal")
    # same totals and overall outcome, but the lines were swapped: still a change
    two = rm.summarize(_lines(("full_refund", 30), ("deny", 0)))
    swapped = rm.summarize(_lines(("deny", 0), ("full_refund", 30)))
    assert rm.classify(two, swapped) == (True, "resolution")


def test_pattern_key_is_about_the_claim_not_the_customer():
    policy = {"total_max_refundable": 120.0, "lines": [
        {"category": "footwear", "condition": "new", "within_window": True, "final_sale": False},
        {"category": "electronics", "condition": None, "within_window": True, "final_sale": False}]}
    key, facts = rm.case_facts("not_as_described", policy, 2)
    assert key == "not_as_described|electronics:none|footwear:new"
    assert facts["amount_band"] == "$75-250" and facts["tier"] == 2
    assert "customer" not in str(facts)


def _row(case_id, key, changed, kind="none", minutes=0, source="review"):
    return {"case_id": case_id, "claim_reason": key.split("|")[0], "pattern_key": key, "changed": changed,
            "change_kind": kind, "source": source, "note": "", "ai_proposal": {"resolution": "deny", "total_refund": 0},
            "human_decision": {"resolution": "partial_refund", "total_refund": 12.5},
            "created_at": datetime(2026, 12, 1, tzinfo=UTC) + timedelta(minutes=minutes)}


def test_patterns_leave_out_the_case_itself_and_count_each_case_once():
    k = "damaged|apparel:like_new"
    rows = [_row("RC2", k, True, "from_deny", 1), _row("pol6__RC2", k, True, "from_deny", 2, "eval_seed"),
            _row("RC3", k, False), _row("RC9", "damaged|home:new", True, "to_deny"),
            _row("pol6__RC1", k, True, "from_deny"),  # an eval copy of the case being reviewed
            _row("RC4", "wrong_item|apparel:new", True, "to_deny")]
    out = rm.patterns_from_rows("RC1", "damaged", k, rows)
    same, broad = out["same_pattern"], out["same_reason"]
    assert (same["reviewed"], same["changed"]) == (2, 1)  # RC2 once (newest copy), RC3; never RC1
    assert same["headline"] == ("Reviewers changed the AI's proposal on 1 of 2 cases like this, "
                                "from a denial to a refund.")
    assert same["examples"][0]["case_id"] == "pol6__RC2" and same["examples"][0]["ai"] == "deny $0.00"
    assert (broad["reviewed"], broad["changed"]) == (3, 2)  # adds RC9; RC4 is another claim reason
    assert rm.patterns_from_rows("RC1", "damaged", k, [])["same_pattern"]["headline"] == "No reviewed cases like this yet."
    one = rm.stats([_row("RC7", k, False)])["headline"]
    assert one == "Reviewers accepted the AI's proposal on the one case like this."
    many = rm.stats([_row("RC7", k, True, "to_deny"), _row("RC8", k, True, "to_deny"), _row("RC6", k, False)])
    assert many["headline"].endswith("2 of 3 cases like this, most often to a denial.")


def test_seeded_rows_map_eval_labels_to_review_actions():
    from scripts.review_memory import label_lines, seed_action
    label = {"lines": [{"return_line_id": "RC5-R1", "expected_resolution": "partial_refund", "expected_refund": 11.98,
                        "expected_disposition": "refurbish", "denial_reason_code": ""}]}
    ln = label_lines(label, "pol6")[0]
    assert ln["return_line_id"] == "pol6__RC5-R1" and ln["refund_amount"] == 11.98 and ln["denial_reason_code"] is None
    assert [seed_action(False, "none"), seed_action(True, "to_deny"), seed_action(True, "amount_down")] == \
        ["approve", "reject", "edit"]


def test_the_ai_never_reads_reviewer_memory():
    """Only the review node writes it and only the API, UI and scripts read it. Nothing that builds a model
    context may touch it, or decisions would stop being reproducible from their recorded versions."""
    for path in (SRC / "llm").rglob("*.py"):
        assert not re.search(r"review_memory|review_feedback", path.read_text()), path
    for name in ("guardrails", "policy"):
        for path in (SRC / name).rglob("*.py"):
            assert "review_memory" not in path.read_text(), path
    nodes = (SRC / "graph" / "nodes.py").read_text()
    uses = re.findall(r"review_memory\.(\w+)", nodes)
    assert uses == ["record"], uses
    assert "review_feedback" not in (SRC / "precedents.py").read_text()


def test_patterns_count_only_reviews_under_the_case_policy_version():
    """A fix in a newer policy makes older corrections out of date: v2's denials of unconfirmed damage
    were fixed in v3, so a v3 case must not see them."""
    k = "damaged|apparel:like_new"
    old = [{**_row(f"RC{i}", k, True, "from_deny"), "policy_version": "v2"} for i in range(2, 6)]
    new = [{**_row("RC9", k, False), "policy_version": "v3"}]
    v3 = rm.patterns_from_rows("RC1", "damaged", k, old + new, policy_version="v3")
    assert (v3["same_pattern"]["reviewed"], v3["same_pattern"]["changed"]) == (1, 0)
    assert v3["policy_version"] == "v3"
    every = rm.patterns_from_rows("RC1", "damaged", k, old + new)
    assert (every["same_pattern"]["reviewed"], every["same_pattern"]["changed"]) == (5, 4)


def test_patterns_fall_back_to_the_newest_other_version_and_say_so():
    k = "damaged|apparel:like_new"
    rows = ([{**_row(f"RC{i}", k, True, "from_deny"), "policy_version": "v2"} for i in range(2, 5)]
            + [{**_row("RC9", k, False), "policy_version": "v3"}])
    v1 = rm.patterns_from_rows("RC1", "damaged", k, rows, policy_version="v1")
    assert (v1["fallback"], v1["shown_version"], v1["policy_version"]) == (True, "v3", "v1")
    assert (v1["same_pattern"]["reviewed"], v1["same_pattern"]["changed"]) == (1, 0)  # v3 only, never a mix
    v3 = rm.patterns_from_rows("RC1", "damaged", k, rows, policy_version="v3")
    assert (v3["fallback"], v3["shown_version"]) == (False, "v3")
    none = rm.patterns_from_rows("RC1", "damaged", k, [], policy_version="v1")
    assert (none["fallback"], none["same_reason"]["reviewed"]) == (False, 0)
    assert rm._version_order("v10") > rm._version_order("v9")
