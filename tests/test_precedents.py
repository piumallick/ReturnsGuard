import asyncio
import math

from returnguard.llm.embeddings import EMBED_DIMS, FakeEmbedder, to_pgvector
from returnguard.precedents import amount_band, build_profile, profile_text


def _state(**over):
    line = {"return_line_id": "RC9-R1", "category": "apparel", "reason_code": "damaged", "condition": "like_new",
            "sku_matches": True, "days_since_delivery": 12, "window_days": 30, "within_window": True,
            "final_sale": False, "restocking_fee": 0.0, "objective_deny_code": None, "max_refundable": 80.0}
    state = {"case_id": "RC9", "claim": {"reason": "damaged", "customer_id": "C1",
                                         "customer_note": "Call me at 555-123-4567 or jo@example.com. It ripped."},
             "order": {"carrier_proof_of_delivery": True},
             "policy": {"lines": [line], "total_max_refundable": 80.0,
                        "ambiguity_reasons": ["RC9-R1: claimed damaged but inspected as like_new"]},
             "facts": {"sanitized_summary": "Seam ripped on first wear. Reach me at jo@example.com",
                       "key_facts": ["seam ripped", "call 555-123-4567"]},
             "risk_score": 0.91, "risk_reasons": ["many recent returns"]}
    state.update(over)
    return state


def test_profile_uses_facts_not_raw_note_or_pii():
    text = profile_text(build_profile(_state()))
    assert "apparel" in text and "inspected like_new" in text and "day 12 of 30-day window" in text
    assert "claimed damaged but inspected as like_new" in text          # conflict kept, line id stripped
    assert "RC9-R1" not in text
    assert "jo@example.com" not in text and "555-123-4567" not in text  # masked
    assert "It ripped." not in text                                     # raw note never used


def test_profile_leaves_out_risk():
    p = build_profile(_state())
    text = profile_text(p)
    assert "risk" not in str(p).lower() and "0.91" not in text and "recent returns" not in text


def test_manipulation_flagged_summary_is_dropped():
    p = build_profile(_state(manipulation_flagged=True))
    assert p["summary"] == "" and p["key_facts"] == []
    assert "Customer account" not in profile_text(p)


def test_no_policy_no_profile():
    assert build_profile(_state(policy=None)) is None


def test_amount_bands():
    assert amount_band(10) == "under $50"
    assert amount_band(100) == "$100-250"
    assert amount_band(900) == "$500 or more"


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b))


def test_fake_embedder_is_deterministic_unit_length_and_ranks_by_overlap():
    base = profile_text(build_profile(_state()))
    near = base.replace("day 12", "day 14")
    far = ("Claim: not received. Amount $250-500. Proof of delivery: no.\n"
           "Line 1: electronics; claimed not received; no inspection condition.")
    res = asyncio.run(FakeEmbedder().embed([base, near, far]))
    v0, v1, v2 = res.vectors
    assert len(v0) == EMBED_DIMS and math.isclose(_cos(v0, v0), 1.0, rel_tol=1e-9)
    assert FakeEmbedder.vector(base) == v0
    assert _cos(v0, v1) > _cos(v0, v2)


def test_pgvector_literal():
    assert to_pgvector([0.5, -0.25]) == "[0.500000,-0.250000]"
