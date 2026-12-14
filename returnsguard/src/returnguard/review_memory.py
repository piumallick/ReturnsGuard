"""Reviewer-correction memory: what people did with the AI's proposals, and the patterns in it.

Every accepted review (approve, edit, reject) is stored with the case's policy facts, the AI's proposal
and the person's decision. Reviewers then see how people handled cases like the one in front of them,
and corrections are exported as eval labels (scripts/review_memory.py).

The AI never reads this memory: not in the reasoner, the votes, the case-file summary or "Ask the AI".
The live system changes only through a versioned policy or prompt release that passes the eval gate,
so every decision stays reproducible from its recorded versions.
"""

from __future__ import annotations

import logging
from collections import Counter

from psycopg.types.json import Jsonb

from returnguard import db
from returnguard.guardrails.pii import mask

log = logging.getLogger("returnguard.review_memory")

KIND_TEXT = {"to_deny": "to a denial", "from_deny": "from a denial to a refund",
             "resolution": "to a different outcome", "amount_down": "to a lower amount",
             "amount_up": "to a higher amount", "no_proposal": "where the AI made no proposal"}
MAX_ROWS = 5000


# ---------------------------------------------------------------- pure helpers

def summarize(lines: list[dict] | None) -> dict | None:
    """{resolution, total_refund, lines} from decision lines, using Decision.overall_resolution's rules."""
    if not lines:
        return None
    slim = [{"return_line_id": ln["return_line_id"], "resolution": str(ln["resolution"]),
             "refund_amount": round(float(ln.get("refund_amount") or 0), 2),
             "disposition": ln.get("disposition"), "denial_reason_code": ln.get("denial_reason_code") or None}
            for ln in lines]
    res = {ln["resolution"] for ln in slim}
    if res == {"deny"}:
        overall = "deny"
    elif "partial_refund" in res or ("deny" in res and len(res) > 1):
        overall = "partial_refund"
    elif res == {"store_credit"}:
        overall = "store_credit"
    else:
        overall = "full_refund"
    return {"resolution": overall, "total_refund": round(sum(ln["refund_amount"] for ln in slim), 2), "lines": slim}


def classify(ai: dict | None, human: dict) -> tuple[bool, str]:
    """(changed, change_kind) comparing the person's decision with the AI's proposal."""
    if ai is None:
        return True, "no_proposal"
    if ai["resolution"] != human["resolution"]:
        if human["resolution"] == "deny":
            return True, "to_deny"
        if ai["resolution"] == "deny":
            return True, "from_deny"
        return True, "resolution"
    diff = human["total_refund"] - ai["total_refund"]
    if abs(diff) > 0.01:
        return True, "amount_down" if diff < 0 else "amount_up"
    per_line = lambda d: {ln["return_line_id"]: ln["resolution"] for ln in d["lines"]}
    if per_line(ai) != per_line(human):
        return True, "resolution"
    return False, "none"


def amount_band(amount: float | None) -> str:
    if amount is None:
        return "unknown"
    return "under $75" if amount < 75 else "$75-250" if amount <= 250 else "over $250"


def case_facts(claim_reason: str, policy: dict | None, tier: int | None) -> tuple[str, dict]:
    """(pattern_key, facts) from the case's policy result. Facts about the claim, never the customer."""
    lines = (policy or {}).get("lines") or []
    line_facts = [{"category": ln.get("category"), "condition": ln.get("condition") or "none",
                   "within_window": ln.get("within_window"), "final_sale": ln.get("final_sale"),
                   "sku_matches": ln.get("sku_matches"), "reason_code": ln.get("reason_code")} for ln in lines]
    sig = sorted(f"{f['category']}:{f['condition']}" for f in line_facts)
    key = "|".join([claim_reason, *sig])
    facts = {"tier": tier, "amount_band": amount_band((policy or {}).get("total_max_refundable")),
             "lines": line_facts}
    return key, facts


def base_case_id(case_id: str) -> str:
    """RC00197 for both RC00197 and its eval copy pol6__RC00197."""
    return case_id.split("__")[-1]


def _describe(d: dict | None) -> str:
    if d is None:
        return "no proposal"
    return f"{d['resolution'].replace('_', ' ')} ${d['total_refund']:.2f}"


def stats(rows: list[dict]) -> dict:
    changed = [r for r in rows if r["changed"]]
    kinds = Counter(r["change_kind"] for r in changed)
    if not rows:
        headline = "No reviewed cases like this yet."
    elif not changed:
        headline = ("Reviewers accepted the AI's proposal on the one case like this." if len(rows) == 1 else
                    f"Reviewers accepted the AI's proposal on all {len(rows)} cases like this.")
    else:
        top = kinds.most_common(1)[0][0]
        noun = "case" if len(rows) == 1 else "cases"
        how = KIND_TEXT.get(top, top) if len(changed) == 1 else f"most often {KIND_TEXT.get(top, top)}"
        headline = f"Reviewers changed the AI's proposal on {len(changed)} of {len(rows)} {noun} like this, {how}."
    recent = sorted(changed, key=lambda r: r["created_at"], reverse=True)[:5]
    return {"reviewed": len(rows), "changed": len(changed), "headline": headline, "by_kind": dict(kinds),
            "sources": dict(Counter(r["source"] for r in rows)),
            "examples": [{"case_id": r["case_id"], "ai": _describe(r["ai_proposal"]),
                          "reviewer": _describe(r["human_decision"]), "kind": r["change_kind"],
                          "source": r["source"], "note": r.get("note") or ""} for r in recent]}


def latest_per_case(rows: list[dict]) -> list[dict]:
    """One review per underlying case (its newest), so a case reviewed again or seeded from several eval
    runs counts once."""
    seen: dict[str, dict] = {}
    for r in rows:
        k = base_case_id(r["case_id"])
        if k not in seen or r["created_at"] > seen[k]["created_at"]:
            seen[k] = r
    return list(seen.values())


def _version_order(v: str | None) -> tuple[int, str]:
    """v2 < v3 < v10; anything unparseable sorts first."""
    digits = "".join(ch for ch in (v or "") if ch.isdigit())
    return (int(digits) if digits else -1, v or "")


def patterns_from_rows(case_id: str, claim_reason: str, pattern_key: str, rows: list[dict],
                       policy_version: str | None = None) -> dict:
    """Feedback on other cases: the same pattern, and the same claim reason. The case itself and its
    eval copies are left out, so a case never counts as its own precedent. With policy_version, only
    reviews made under that version count: they show how the AI behaved under the rules this case is on,
    and a fix shipped in a later version makes earlier corrections out of date.

    Fallback: if no review under the case's version has this claim reason, the newest other version
    that has some is used instead, and the result says so (fallback, shown_version). One version only,
    never a mix, so a correction that a later version fixed is not counted next to the fix."""
    base = base_case_id(case_id)
    candidates = [r for r in rows if base_case_id(r["case_id"]) != base and r["claim_reason"] == claim_reason]
    shown, fallback = policy_version, False
    if policy_version is not None:
        own = [r for r in candidates if r.get("policy_version") == policy_version]
        if not own:
            others = {r.get("policy_version") for r in candidates if r.get("policy_version")}
            if others:
                shown, fallback = max(others, key=_version_order), True
                own = [r for r in candidates if r.get("policy_version") == shown]
        candidates = own
    others = latest_per_case(candidates)
    return {"case_id": case_id, "pattern_key": pattern_key, "policy_version": policy_version,
            "shown_version": shown, "fallback": fallback,
            "same_pattern": stats([r for r in others if r["pattern_key"] == pattern_key]),
            "same_reason": stats(others),
            "note": "Reviewer aid only. The AI never sees this; changes reach it only through a new "
                    "policy or prompt version."}


# ---------------------------------------------------------------- database

async def record(*, feedback_id: str, case_id: str, source: str, reviewer_id: str, action: str,
                 claim_reason: str, policy: dict | None, tier: int | None, ai_lines: list[dict] | None,
                 human_lines: list[dict], note: str = "", versions: dict | None = None) -> dict | None:
    """Store one accepted review. Never raises: memory must not block a review."""
    try:
        ai, human = summarize(ai_lines), summarize(human_lines)
        if human is None:
            return None
        changed, kind = classify(ai, human)
        key, facts = case_facts(claim_reason, policy, tier)
        v = versions or {}
        async with db.conn() as c:
            await c.execute(
                "INSERT INTO review_feedback (feedback_id, case_id, source, reviewer_id, action, changed, change_kind, "
                "claim_reason, pattern_key, facts, ai_proposal, human_decision, note, policy_version, prompt_version, "
                "model_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (feedback_id) DO NOTHING",
                (feedback_id, case_id, source, reviewer_id, action, changed, kind, claim_reason, key, Jsonb(facts),
                 Jsonb(ai) if ai else None, Jsonb(human), mask(note or "")[:1000] or None,
                 v.get("policy_version") or (policy or {}).get("policy_version"), v.get("reasoner_prompt"),
                 v.get("reasoner_model")))
        return {"changed": changed, "change_kind": kind, "pattern_key": key}
    except Exception as exc:  # noqa: BLE001
        log.warning("review memory not recorded for %s: %s", case_id, exc)
        return None


async def patterns_for_case(case: dict) -> dict:
    """Patterns for a case row from return_case (needs case_id, claim, case_file, tier)."""
    cf = case.get("case_file") or {}
    reason = (case.get("claim") or {}).get("reason") or ""
    key, _ = case_facts(reason, cf.get("policy"), case.get("tier"))
    version = (cf.get("policy") or {}).get("policy_version")  # the version this case is pinned to
    async with db.conn() as c:
        cur = await c.execute(
            "SELECT case_id, source, changed, change_kind, claim_reason, pattern_key, ai_proposal, human_decision, "
            "note, policy_version, created_at FROM review_feedback WHERE claim_reason = %s "
            "ORDER BY created_at DESC LIMIT %s",  # every version: patterns_from_rows picks one
            (reason, MAX_ROWS))
        rows = await cur.fetchall()
    return patterns_from_rows(case["case_id"], reason, key, rows, policy_version=version)
