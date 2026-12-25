"""Intake + status + webhooks + review + ops API (FastAPI). The gateway boundary in A16:
API keys, HMAC-signed webhooks and schema validation happen here; nothing here decides a case."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from returnguard import db, policy_rag, precedents, review_memory
from returnguard.config import get_settings
from returnguard.llm.router import LLMUnavailable, get_router
from returnguard.models import ClaimIn, CustomerReply, ReviewAction, ReviewerAnswer, ReviewerQuestion
from returnguard.observability import setup_tracing
from returnguard.policy import preview as policy_preview


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_tracing("returnguard-api")
    await db.get_pool()
    app.state.redis = await create_pool(RedisSettings.from_dsn(get_settings().redis_url))
    yield
    await app.state.redis.close()
    await db.close_pool()


# Eval runs prefix case IDs ("e1765__RC00042"); keep them out of the reviewer and ops views.
NOT_EVAL = "case_id NOT LIKE '%%\\_\\_%%'"

app = FastAPI(title="ReturnGuard API", version="0.1.0", lifespan=lifespan)


def _key_check(expected: str):
    def dep(x_api_key: str = Header(default="")):
        if not hmac.compare_digest(x_api_key, expected):
            raise HTTPException(401, "invalid API key")
    return dep


intake_auth = _key_check(get_settings().intake_api_key)
reviewer_auth = _key_check(get_settings().reviewer_api_key)
ops_auth = _key_check(get_settings().ops_api_key)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


# ---------------------------------------------------------------- claims (FR-01, FR-19)

@app.post("/claims", status_code=202, dependencies=[Depends(intake_auth)])
async def submit_claim(claim: ClaimIn, request: Request):
    case_id = claim.case_id or f"RC-{uuid.uuid4().hex[:12]}"
    body = claim.model_dump(mode="json") | {"case_id": case_id}
    created = await db.create_case(case_id, body)
    if created:
        await request.app.state.redis.enqueue_job("process_case", case_id, _job_id=f"process-{case_id}")
    case = await db.get_case(case_id)
    return {"case_id": case_id, "status": case["status"], "duplicate": not created}


@app.post("/claims/{case_id}/reply", status_code=202, dependencies=[Depends(intake_auth)])
async def customer_reply(case_id: str, reply: CustomerReply, request: Request):
    """The customer's answer to a reviewer's question (policy v4.1). Accepted only while the case waits for it."""
    case = await db.get_case(case_id)
    if not case or case["status"] != "awaiting_customer":
        raise HTTPException(409, "no question is waiting for this case")
    await request.app.state.redis.enqueue_job("resume_case", case_id, {"event": "customer_reply", "text": reply.message},
                                              _job_id=f"reply-{case_id}")
    return {"queued": True}


@app.get("/claims/{case_id}", dependencies=[Depends(intake_auth)])
async def claim_status(case_id: str):
    case = await db.get_case(case_id)
    if not case:
        raise HTTPException(404, "case not found")
    async with db.conn() as c:
        cur = await c.execute("SELECT decision_id, resolution, refund_amount, lines, decided_by, denial_reason_code, "
                              "created_at FROM decision WHERE case_id = %s ORDER BY created_at DESC LIMIT 1", (case_id,))
        decision = await cur.fetchone()
        cur = await c.execute("SELECT effect_type, step_no, status, attempts FROM outbox WHERE case_id = %s "
                              "ORDER BY step_no", (case_id,))
        effects = await cur.fetchall()
    proposal = (case.get("case_file") or {}).get("proposal")
    return {"case_id": case_id, "status": case["status"], "tier": case["tier"],
            "confidence": float(case["composite_confidence"]) if case["composite_confidence"] is not None else None,
            "escalation_reason": case["escalation_reason"], "cost_usd": float(case["cost_usd"]),
            "created_at": case["created_at"], "resolved_at": case["resolved_at"],
            "decision": decision, "proposal": proposal, "effects": effects}


# ---------------------------------------------------------------- WMS webhook (FR-07)

WMS_EVENTS = {"return.received", "return.carrier_accepted", "return.lost"}


@app.post("/webhooks/wms")
async def wms_webhook(request: Request, x_signature: str = Header(default="")):
    raw = await request.body()
    expected = hmac.new(get_settings().wms_webhook_secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(x_signature, expected):
        raise HTTPException(401, "bad signature")
    event = json.loads(raw)
    if (event.get("type") not in WMS_EVENTS or not event.get("event_id") or not event.get("case_id")
            or (event["type"] == "return.carrier_accepted" and not event.get("at"))):
        raise HTTPException(422, "unsupported event")
    async with db.conn() as c:
        cur = await c.execute("INSERT INTO webhook_seen (event_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING event_id",
                              (event["event_id"],))
        fresh = await cur.fetchone() is not None
    if not fresh:
        return {"duplicate": True}
    case = await db.get_case(event["case_id"])
    if event["type"] == "return.carrier_accepted":
        # TRANSIT-LIMIT: the carrier's scan stops the 14-day clock and starts the 30-day transit limit.
        async with db.conn() as c:
            await c.execute("UPDATE return_case SET carrier_accepted_at = %s WHERE case_id = %s "
                            "AND carrier_accepted_at IS NULL", (event["at"], event["case_id"]))
    elif case and case["status"] == "parked":
        resume = {"return.received": "received", "return.lost": "lost"}[event["type"]]
        await request.app.state.redis.enqueue_job("resume_case", event["case_id"], {"event": resume},
                                                  _job_id=f"resume-{event['event_id']}")
    await db.audit(event["case_id"], "wms_event", {"event_id": event["event_id"], "type": event["type"]})
    return {"duplicate": False}


# ---------------------------------------------------------------- human review (FR-13 to FR-15)

@app.get("/review/queue", dependencies=[Depends(reviewer_auth)])
async def review_queue(limit: int = 50):
    async with db.conn() as c:
        cur = await c.execute(
            "SELECT case_id, order_id, tier, escalation_reason, composite_confidence, updated_at, "
            "claim->>'reason' AS claim_reason, "
            "(SELECT sum((l->>'refund_amount')::numeric) FROM jsonb_array_elements("
            "CASE WHEN jsonb_typeof(case_file->'proposal'->'lines') = 'array' "
            "THEN case_file->'proposal'->'lines' ELSE '[]'::jsonb END) l) AS proposed_refund, "
            "updated_at + interval '24 hours' AS sla_due FROM return_case WHERE status = 'awaiting_review' "
            f"AND {NOT_EVAL} ORDER BY updated_at LIMIT %s", (limit,))
        return await cur.fetchall()


@app.get("/review/cases/{case_id}", dependencies=[Depends(reviewer_auth)])
async def review_case(case_id: str):
    case = await db.get_case(case_id)
    if not case:
        raise HTTPException(404, "case not found")
    async with db.conn() as c:
        cur = await c.execute("SELECT evidence_id, source, payload, stale, missing FROM evidence WHERE case_id = %s",
                              (case_id,))
        evidence = await cur.fetchall()
        cur = await c.execute("SELECT event, detail, at FROM audit_log WHERE case_id = %s ORDER BY seq", (case_id,))
        audit = await cur.fetchall()
    return {"case": {k: case[k] for k in ("case_id", "order_id", "status", "tier", "escalation_reason")},
            "case_file": case["case_file"], "evidence": evidence, "audit": audit}


@app.get("/review/cases/{case_id}/similar", dependencies=[Depends(reviewer_auth)])
async def similar_cases(case_id: str, k: int = 5):
    """Resolved cases like this one, for the reviewer's reference. Never shown to a model."""
    if not await db.get_case(case_id):
        raise HTTPException(404, "case not found")
    return await precedents.search(case_id, k=max(1, min(k, 20)))


@app.get("/review/cases/{case_id}/policy-preview", dependencies=[Depends(reviewer_auth)])
async def case_policy_preview(case_id: str):
    """The policy engine rerun on this case's stored evidence under every policy version. Decides nothing."""
    case = await db.get_case(case_id)
    if not case:
        raise HTTPException(404, "case not found")
    async with db.conn() as c:
        cur = await c.execute("SELECT source, payload FROM evidence WHERE case_id = %s AND NOT missing", (case_id,))
        evidence = await cur.fetchall()
    return policy_preview.preview(case_id, case["claim"], evidence)


@app.get("/review/cases/{case_id}/review-patterns", dependencies=[Depends(reviewer_auth)])
async def case_review_patterns(case_id: str):
    """How reviewers handled cases like this one (reviewer-correction memory). For people only:
    never added to any model's context."""
    case = await db.get_case(case_id)
    if not case:
        raise HTTPException(404, "case not found")
    return await review_memory.patterns_for_case(case)


DECIDED_SQL = """
            SELECT c.case_id, c.order_id, c.customer_id, c.claim->>'reason' AS claim_reason, c.tier, c.status,
                   c.composite_confidence, d.resolution, d.refund_amount, d.decided_by, d.rationale, d.lines,
                   d.denial_reason_code, d.created_at AS decided_at, c.resolved_at,
                   (SELECT jsonb_build_object('subject', o.payload->>'subject', 'body', o.payload->>'body',
                                              'source', o.payload->>'source', 'status', o.status)
                      FROM outbox o WHERE o.decision_id = d.decision_id AND o.effect_type = 'notify_customer'
                     LIMIT 1) AS customer_message
              FROM return_case c
              JOIN LATERAL (SELECT * FROM decision d WHERE d.case_id = c.case_id
                             ORDER BY created_at DESC LIMIT 1) d ON true
             WHERE d.resolution {op} 'deny' AND {not_eval}
             ORDER BY d.created_at DESC LIMIT %s"""


async def _decided(op: str, limit: int):
    async with db.conn() as c:
        cur = await c.execute(DECIDED_SQL.format(op=op, not_eval=NOT_EVAL.replace("case_id", "c.case_id")),
                              (max(1, min(limit, 5000)),))
        return await cur.fetchall()


@app.get("/review/accepted", dependencies=[Depends(reviewer_auth)])
async def accepted_claims(limit: int = 500):
    """Claims whose latest decision grants a refund (full or partial), newest first. Read-only."""
    return await _decided("<>", limit)


@app.get("/review/rejected", dependencies=[Depends(reviewer_auth)])
async def rejected_claims(limit: int = 500):
    """Claims whose latest decision denies every item, newest first. Read-only."""
    return await _decided("=", limit)


@app.get("/review/messages", dependencies=[Depends(reviewer_auth)])
async def customer_messages(limit: int = 500):
    """Every customer outcome message queued, refunds and denials alike, newest first. Read-only."""
    async with db.conn() as c:
        cur = await c.execute(f"""
            SELECT o.case_id, c.order_id, c.customer_id, d.resolution, d.refund_amount, d.decided_by,
                   o.payload->>'subject' AS subject, o.payload->>'body' AS body,
                   o.payload->>'source' AS source, o.status, o.attempts, o.last_error,
                   o.created_at AS queued_at,
                   CASE WHEN o.status = 'done' THEN o.updated_at END AS sent_at
              FROM outbox o
              JOIN decision d ON d.decision_id = o.decision_id
              JOIN return_case c ON c.case_id = o.case_id
             WHERE o.effect_type = 'notify_customer' AND {NOT_EVAL.replace('case_id', 'o.case_id')}
             ORDER BY o.created_at DESC LIMIT %s""", (max(1, min(limit, 5000)),))
        return await cur.fetchall()


MAX_QUESTIONS_PER_CASE = 20


@app.post("/review/cases/{case_id}/ask", dependencies=[Depends(reviewer_auth)])
async def ask_about_case(case_id: str, q: ReviewerQuestion):
    """Let a reviewer ask the AI about a case waiting for them ("why 50% and not 70%?").
    Advisory only: the answer is shown and audited, never acted on. Same masked context as the case file."""
    case = await db.get_case(case_id)
    if not case:
        raise HTTPException(404, "case not found")
    if case["status"] != "awaiting_review" or not case.get("case_file"):
        raise HTTPException(409, "questions are only for cases waiting for review")
    async with db.conn() as c:
        cur = await c.execute("SELECT detail FROM audit_log WHERE case_id = %s AND event = 'reviewer_question' "
                              "ORDER BY seq", (case_id,))
        earlier = [r["detail"] for r in await cur.fetchall()]
        cur = await c.execute("SELECT evidence_id, source FROM evidence WHERE case_id = %s AND NOT missing",
                              (case_id,))
        evidence = await cur.fetchall()
    if len(earlier) >= MAX_QUESTIONS_PER_CASE:
        raise HTTPException(429, f"at most {MAX_QUESTIONS_PER_CASE} questions per case")
    cf = case["case_file"]
    ctx = {"case_file": {k: cf.get(k) for k in ("proposal", "policy", "risk", "confidence", "confidence_parts",
                                                 "escalation_reasons", "intake_facts", "summary")},
           "evidence": evidence,
           "earlier_questions": [{"question": e["question"], "answer": e["answer"]} for e in earlier[-5:]],
           "question": q.question}
    try:
        res = await get_router().run("reviewer_qa", ctx, ReviewerAnswer)  # the router masks PII
    except LLMUnavailable as exc:
        raise HTTPException(503, "The AI is unavailable right now. Try again shortly.") from exc
    ans: ReviewerAnswer = res.obj
    detail = {"reviewer": q.reviewer_id, "question": q.question, "answer": ans.answer,
              "facts_used": ans.facts_used, "model": res.model, "prompt_version": res.prompt_version,
              "cost_usd": res.cost_usd}
    await db.audit(case_id, "reviewer_question", detail)
    async with db.conn() as c:
        await c.execute("UPDATE return_case SET cost_usd = cost_usd + %s WHERE case_id = %s",
                        (res.cost_usd, case_id))
    return detail


# ---------------------------------------------------------------- policy assistant (RAG over docs/policy.md)

class PolicyQuestion(BaseModel):
    reviewer_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=3, max_length=500)
    case_id: str | None = Field(default=None, max_length=64)   # answer under this case's policy version
    policy_version: str | None = Field(default=None, pattern=r"^v\d+(\.\d+)?$")


async def _version_for(case_id: str | None, version: str | None) -> str | None:
    if version:
        return version
    if case_id:
        case = await db.get_case(case_id)
        if not case:
            raise HTTPException(404, "case not found")
        return ((case.get("case_file") or {}).get("policy") or {}).get("policy_version")
    return None


@app.get("/policy/search", dependencies=[Depends(reviewer_auth)])
async def policy_search(q: str, k: int = 5, version: str | None = None, case_id: str | None = None):
    """The policy sections that best match a question, verbatim. No model answer, no cost beyond embedding."""
    if not 3 <= len(q) <= 500:
        raise HTTPException(422, "q must be 3 to 500 characters")
    v = await _version_for(case_id, version)
    hits, _ = await policy_rag.search(q, version=v, k=max(1, min(k, 10)))
    return {"question": q, "policy_version": v, "sections": [h.passage() for h in hits]}


@app.post("/policy/ask", dependencies=[Depends(reviewer_auth)])
async def policy_ask(q: PolicyQuestion):
    """Answer a policy question from the policy document only, with the sections it rests on. Advisory:
    logged, never acted on. A question the document doesn't cover gets "not covered", not a guess."""
    v = await _version_for(q.case_id, q.policy_version)
    try:
        res = await policy_rag.ask(q.question, version=v)
    except LLMUnavailable as exc:
        raise HTTPException(503, "The AI is unavailable right now. Use /policy/search for the sections.") from exc
    await db.audit(q.case_id, "policy_question", {"reviewer": q.reviewer_id, "question": q.question,
                                                  "covered": res["covered"], "citations": res["citations"],
                                                  "policy_version": res["policy_version"], "cost_usd": res["cost_usd"]})
    return res


@app.post("/review/cases/{case_id}/action", status_code=202, dependencies=[Depends(reviewer_auth)])
async def review_action(case_id: str, action: ReviewAction, request: Request):
    case = await db.get_case(case_id)
    if not case or case["status"] != "awaiting_review":
        raise HTTPException(409, "case is not awaiting review")
    job = f"review-{case_id}-{uuid.uuid4().hex[:8]}"
    await request.app.state.redis.enqueue_job("resume_case", case_id, action.model_dump(mode="json"), _job_id=job)
    return {"queued": True}


# ---------------------------------------------------------------- ops (BR-08, BR-10)

class KillSwitch(BaseModel):
    on: bool
    actor: str


@app.get("/admin/kill-switch", dependencies=[Depends(ops_auth)])
async def get_kill_switch():
    return {"on": await db.kill_switch_on()}


@app.post("/admin/kill-switch", dependencies=[Depends(ops_auth)])
async def set_kill_switch(body: KillSwitch):
    await db.set_kill_switch(body.on, body.actor)
    return {"on": body.on}


@app.get("/metrics/summary", dependencies=[Depends(ops_auth)])
async def metrics_summary():
    async with db.conn() as c:
        cur = await c.execute(f"""
            SELECT count(*) AS cases,
                   count(*) FILTER (WHERE status = 'resolved' AND decided_by LIKE 'system:%%') AS auto_resolved,
                   count(*) FILTER (WHERE status = 'awaiting_review') AS awaiting_review,
                   count(*) FILTER (WHERE status = 'parked') AS parked,
                   count(*) FILTER (WHERE decided_by LIKE 'human:%%') AS human_decided,
                   round(avg(cost_usd)::numeric, 5) AS avg_cost_usd,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY seconds_to_resolve)
                       FILTER (WHERE decided_by LIKE 'system:%%') AS p95_auto_seconds
              FROM case_summary WHERE {NOT_EVAL}""")
        overall = await cur.fetchone()
        cur = await c.execute(f"""
            SELECT e.payload->>'segment' AS segment, count(*) AS decisions,
                   count(*) FILTER (WHERE d.resolution = 'deny') AS denials
              FROM case_summary d
              JOIN evidence e ON e.case_id = d.case_id AND e.source = 'history'
             WHERE d.resolution IS NOT NULL AND {NOT_EVAL.replace('case_id', 'd.case_id')} GROUP BY 1 ORDER BY 1""")
        by_segment = await cur.fetchall()
    return {"overall": overall, "denials_by_segment": by_segment}
