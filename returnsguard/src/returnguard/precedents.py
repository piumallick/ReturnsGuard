"""Similar past cases for human reviewers (retrieval over our own resolved cases).

Rules this module keeps:
- Reviewer aid only. Precedents are shown in the review UI; they are never put in a model prompt
  and never change a decision, a tier or the confidence gate. The AI never sees them, so a past
  customer's text cannot steer a new case.
- Profiles are built from structured policy facts plus the masked intake summary. The raw
  customer note is never stored here, and a summary flagged for manipulation is left out.
- The risk score is left out, and search excludes the same customer: precedent is about what the
  claim and the evidence looked like, not about suspicion of the person (BRD rule 2). The
  customer's own history is already in the case evidence.
- Only resolved cases are returned, with the same claim reason, newest decision per case.

Flow: prepare_case_file and executor save a profile -> the scheduler embeds pending profiles ->
GET /review/cases/{id}/similar runs a pgvector cosine search.
"""

from __future__ import annotations

import logging
import re

from psycopg.types.json import Jsonb

from returnguard import db
from returnguard.config import get_settings
from returnguard.guardrails.pii import mask
from returnguard.llm.embeddings import get_embedder, to_pgvector

log = logging.getLogger("returnguard.precedents")
_LINE_PREFIX = re.compile(r"^[A-Za-z0-9_-]+-R\d+:\s*")   # "RC00012-R1: claimed damaged..." -> "claimed damaged..."
_AMOUNT_BANDS = [(50, "under $50"), (100, "$50-100"), (250, "$100-250"), (500, "$250-500")]


# ---------------------------------------------------------------- profile (pure)

def amount_band(amount: float) -> str:
    for upper, label in _AMOUNT_BANDS:
        if amount < upper:
            return label
    return "$500 or more"


def build_profile(state: dict) -> dict | None:
    """The searchable description of a case. None when there are no policy facts to describe."""
    policy = state.get("policy")
    if not policy:
        return None
    facts = state.get("facts") or {}
    flagged = bool(state.get("manipulation_flagged") or facts.get("manipulation_detected"))
    lines = [{"category": ln.get("category"), "reason_code": ln.get("reason_code"), "condition": ln.get("condition"),
              "sku_matches": ln.get("sku_matches"), "days_since_delivery": ln.get("days_since_delivery"),
              "window_days": ln.get("window_days"), "within_window": ln.get("within_window"),
              "final_sale": ln.get("final_sale"), "restocking_fee": bool(ln.get("restocking_fee")),
              "objective_deny_code": ln.get("objective_deny_code")} for ln in policy.get("lines", [])]
    return {
        "claim_reason": state["claim"]["reason"],
        "proof_of_delivery": bool((state.get("order") or {}).get("carrier_proof_of_delivery")),
        "amount_band": amount_band(float(policy.get("total_max_refundable") or 0)),
        "lines": lines,
        "conflicts": sorted({_LINE_PREFIX.sub("", r) for r in policy.get("ambiguity_reasons", [])}),
        "summary": "" if flagged else mask(facts.get("sanitized_summary") or "")[:300],
        "key_facts": [] if flagged else [mask(f)[:160] for f in (facts.get("key_facts") or [])[:4]],
    }


def profile_text(p: dict) -> str:
    """Plain sentences, so both the hashing embedder and real embedding models see the same facts."""
    pod = "yes" if p["proof_of_delivery"] else "no"
    out = [f"Claim: {p['claim_reason'].replace('_', ' ')}. Amount {p['amount_band']}. Proof of delivery: {pod}."]
    for n, ln in enumerate(p["lines"], start=1):
        bits = [ln["category"] or "unknown category", f"claimed {str(ln['reason_code']).replace('_', ' ')}"]
        bits.append(f"inspected {ln['condition']}" if ln["condition"] else "no inspection condition")
        if ln["sku_matches"] is not None:
            bits.append("scanned SKU matches order" if ln["sku_matches"] else "scanned SKU differs from order")
        if ln["days_since_delivery"] is not None:
            bits.append(f"day {ln['days_since_delivery']} of {ln['window_days']}-day window"
                        + ("" if ln["within_window"] else " (outside window)"))
        if ln["final_sale"]:
            bits.append("final sale")
        if ln["restocking_fee"]:
            bits.append("restocking fee applies")
        if ln["objective_deny_code"]:
            bits.append(f"policy fact: {ln['objective_deny_code'].replace('_', ' ')}")
        out.append(f"Line {n}: " + "; ".join(bits) + ".")
    if p["conflicts"]:
        out.append("Conflicts: " + "; ".join(p["conflicts"]) + ".")
    if p["summary"]:
        out.append(f"Customer account: {p['summary']}")
    return "\n".join(out)


# ---------------------------------------------------------------- storage

async def save_profile(state: dict) -> bool:
    """Upsert the case's profile. Keeps an existing vector if the text did not change."""
    profile = build_profile(state)
    if profile is None:
        return False
    async with db.conn() as c:
        await c.execute(
            """INSERT INTO case_profile (case_id, customer_id, claim_reason, profile, profile_text)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (case_id) DO UPDATE SET profile = EXCLUDED.profile, profile_text = EXCLUDED.profile_text,
                 embedding = CASE WHEN case_profile.profile_text = EXCLUDED.profile_text
                                  THEN case_profile.embedding END,
                 embed_model = CASE WHEN case_profile.profile_text = EXCLUDED.profile_text
                                    THEN case_profile.embed_model END,
                 updated_at = now()""",
            (state["case_id"], state["claim"]["customer_id"], profile["claim_reason"], Jsonb(profile),
             profile_text(profile)))
    return True


async def embed_pending(case_ids: list[str] | None = None, limit: int = 64) -> tuple[int, float]:
    """Embed profiles with no vector, or a vector from a different model. Returns (count, cost_usd)."""
    embedder = get_embedder()
    if embedder is None:
        return 0, 0.0
    async with db.conn() as c:
        if case_ids is not None:
            cur = await c.execute("SELECT case_id, profile_text FROM case_profile WHERE case_id = ANY(%s) "
                                  "AND embed_model IS DISTINCT FROM %s", (case_ids, embedder.model))
        else:
            cur = await c.execute("SELECT case_id, profile_text FROM case_profile "
                                  "WHERE embed_model IS DISTINCT FROM %s ORDER BY updated_at LIMIT %s",
                                  (embedder.model, limit))
        rows = await cur.fetchall()
    if not rows:
        return 0, 0.0
    res = await embedder.embed([r["profile_text"] for r in rows])
    async with db.conn() as c, c.transaction():
        for r, vec in zip(rows, res.vectors):
            # Only if the text is still the one we embedded (a concurrent save may have changed it).
            await c.execute("UPDATE case_profile SET embedding = %s::vector, embed_model = %s "
                            "WHERE case_id = %s AND profile_text = %s",
                            (to_pgvector(vec), res.model, r["case_id"], r["profile_text"]))
    return len(rows), res.cost_usd


# ---------------------------------------------------------------- search

SEARCH_SQL = """
SELECT p.case_id, p.profile, p.profile_text, 1 - (p.embedding <=> %(q)s::vector) AS similarity,
       c.resolved_at, d.resolution, d.refund_amount, d.decided_by, d.denial_reason_code, d.rationale
  FROM case_profile p
  JOIN return_case c ON c.case_id = p.case_id AND c.status = 'resolved'
  JOIN LATERAL (SELECT * FROM decision x WHERE x.case_id = p.case_id ORDER BY x.created_at DESC LIMIT 1) d ON true
 WHERE p.embed_model = %(model)s AND p.claim_reason = %(reason)s
   AND p.case_id <> %(case_id)s AND p.customer_id <> %(customer_id)s
   AND p.case_id NOT LIKE '%%\\_\\_%%'  -- eval-run copies (<prefix>__RC...) are not real precedents
 ORDER BY p.embedding <=> %(q)s::vector
 LIMIT %(k)s
"""


async def search(case_id: str, k: int = 5) -> dict:
    """Resolved precedents for one case. status: ok | not_indexed | unavailable."""
    embedder = get_embedder()
    if embedder is None:
        return {"status": "unavailable", "reason": "no embedding provider configured", "cases": []}
    async with db.conn() as c:
        cur = await c.execute("SELECT customer_id, claim_reason, embedding::text AS q, embed_model "
                              "FROM case_profile WHERE case_id = %s", (case_id,))
        me = await cur.fetchone()
    if me is None or me["q"] is None or me["embed_model"] != embedder.model:
        return {"status": "not_indexed", "reason": "this case has not been indexed yet", "cases": []}
    min_sim = get_settings().precedent_min_similarity
    async with db.conn() as c, c.transaction():
        # Keep scanning the HNSW index until k rows survive the filters (pgvector >= 0.8).
        await c.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
        cur = await c.execute(SEARCH_SQL, {"q": me["q"], "model": embedder.model, "reason": me["claim_reason"],
                                           "case_id": case_id, "customer_id": me["customer_id"], "k": k})
        rows = await cur.fetchall()
    cases = [{"case_id": r["case_id"], "similarity": round(float(r["similarity"]), 3),
              "resolution": r["resolution"], "refund_amount": float(r["refund_amount"]),
              "decided_by": r["decided_by"].split(":")[0], "denial_reason_code": r["denial_reason_code"],
              "rationale": mask(r["rationale"] or "")[:500], "facts": r["profile_text"],
              "resolved_at": r["resolved_at"]}
             for r in rows if float(r["similarity"]) >= min_sim]
    return {"status": "ok", "model": embedder.model, "cases": cases}
