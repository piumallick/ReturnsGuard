"""Amount-aware consistency, fitted weights and the reviewer Q&A plumbing."""

import json

import pytest

from evals import calibrate
from returnguard.guardrails import confidence
from returnguard.llm.providers import FakeProvider
from returnguard.models import Decision, ResampleVote, ReviewerAnswer


def _decision(*lines):
    return Decision.model_validate({"lines": [
        {"return_line_id": rid, "resolution": res, "refund_amount": amt, "disposition": "none",
         "denial_reason_code": "item_matches_order" if res == "deny" else None, "rationale": "r", "evidence_ids": []}
        for rid, res, amt in lines]})


def _vote(**amounts):
    return {rid: {"resolution": "partial_refund", "refund_amount": amt} for rid, amt in amounts.items()}


def test_same_label_different_amount_is_not_agreement():
    d = _decision(("L1", "partial_refund", 50.0))
    assert confidence.consistency(d, [_vote(L1=20.0)], {"L1": 100.0}) < 0.5


def test_near_identical_amount_agrees_even_with_other_label():
    d = _decision(("L1", "full_refund", 50.0))
    assert confidence.consistency(d, [_vote(L1=49.60)], {"L1": 50.0}) == 1.0


def test_agreement_falls_with_distance_and_bottoms_out():
    a = [confidence.line_agreement(50, x, 100) for x in (50, 45, 40, 30, 0)]
    assert a[0] == a[1] == 1.0 and 1.0 > a[2] > a[3] > a[4] == 0.0


def test_missing_line_scores_zero_and_no_votes_is_neutral():
    d = _decision(("L1", "deny", 0.0), ("L2", "full_refund", 30.0))
    assert confidence.consistency(d, [_vote(L1=0.0)], {"L1": 40.0, "L2": 30.0}) == 0.5
    assert confidence.consistency(d, [], {}) == 0.5


def test_fake_votes_have_amounts():
    line = {"return_line_id": "L1", "reason_code": "changed_mind", "condition": "new", "max_refundable": 25.0,
            "line_total": 25.0}
    for task in ("_resample", "_resample_alt"):
        vote = ResampleVote.model_validate(getattr(FakeProvider(), task)({"lines": [line]})).as_vote()
        assert vote == {"L1": {"resolution": "full_refund", "refund_amount": 25.0}}


def test_weights_file_used_and_bad_file_falls_back(tmp_path, monkeypatch):
    f = tmp_path / "w.json"
    monkeypatch.setattr(confidence, "WEIGHTS_FILE", f)
    good = {"evidence": 0.1, "validation": 0.2, "consistency": 0.7, "self_rating": 0.0}
    f.write_text(json.dumps({"weights": good}))
    confidence.load_weights.cache_clear()
    assert confidence.load_weights() == good
    f.write_text(json.dumps({"weights": {**good, "self_rating": 0.5}}))  # does not sum to 1
    confidence.load_weights.cache_clear()
    assert confidence.load_weights() == confidence.DEFAULT_WEIGHTS
    confidence.load_weights.cache_clear()


def test_shipped_weights_are_valid():
    confidence.load_weights.cache_clear()
    w = confidence.load_weights()
    assert set(w) == set(confidence.DEFAULT_WEIGHTS) and abs(sum(w.values()) - 1) < 1e-6


def test_calibration_finds_the_informative_part():
    # Correctness follows consistency; self_rating is noise. The fit should weight them accordingly.
    rows = []
    for i in range(200):
        c = (i % 10) / 9
        rows.append({"parts": {"evidence": 1.0, "validation": 1.0, "consistency": c, "self_rating": (i * 7 % 10) / 9},
                     "correct": int((i * 37 % 100) / 100 < c)})
    w = calibrate.fit(rows, calibrate.grid())
    assert w["consistency"] > 0.5 and w["self_rating"] <= 0.15
    assert calibrate.brier(rows, w) < calibrate.brier(rows, confidence.DEFAULT_WEIGHTS)
    assert len(calibrate.grid()) == 1771


def test_fake_reviewer_answer_validates():
    ctx = {"proposal": {"lines": [{"return_line_id": "L1", "rationale": "Inspected 'good', half refund."}]}}
    ans = ReviewerAnswer.model_validate(FakeProvider._reviewer_qa(ctx))
    assert "half refund" in ans.answer and ans.facts_used == ["L1"]


@pytest.mark.parametrize("question,ok", [("Why 50%?", True), ("hi", False), ("x" * 501, False)])
def test_reviewer_question_limits(question, ok):
    from pydantic import ValidationError

    from returnguard.models import ReviewerQuestion
    try:
        ReviewerQuestion(reviewer_id="r1", question=question)
        assert ok
    except ValidationError:
        assert not ok


def test_router_has_reviewer_and_vote_prompts():
    from returnguard.llm.router import PROMPT_VERSION, TASK_CLASS, load_prompt
    for task in ("resample", "resample_alt", "reviewer_qa"):
        assert task in TASK_CLASS and load_prompt(PROMPT_VERSION[task])


def test_lock_acquired_clears_stale_requeued_status(monkeypatch):
    import asyncio

    from returnguard.graph import nodes

    async def got(*_a):
        return True
    monkeypatch.setattr(nodes.lock, "acquire", got)
    out = asyncio.run(nodes.acquire_order_lock({"case_id": "C1", "claim": {"order_id": "O1"}, "status": "requeued"}))
    assert out == {"lock_acquired": True, "status": "processing"}
