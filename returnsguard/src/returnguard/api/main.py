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
from pydantic import BaseModel

from returnguard import db, precedents
from returnguard.config import get_settings
from returnguard.models import ClaimIn, ReviewAction
from returnguard.observability import setup_tracing


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_tracing("returnguard-api")
    await db.get_pool()
    app.state.redis = await create_pool(RedisSettings.from_dsn(get_settings().redis_url))
    yield
    await app.state.redis.close()
    await db.close_pool()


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

@app.post("/webhooks/wms")
async def wms_webhook(request: Request, x_signature: str = Header(default="")):
    raw = await request.body()
    expected = hmac.new(get_settings().wms_webhook_secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(x_signature, expected):
        raise HTTPException(401, "bad signature")
    event = json.loads(raw)
    if event.get("type") != "return.received" or not event.get("event_id") or not event.get("case_id"):
        raise HTTPException(422, "unsupported event")
    async with db.conn() as c:
        cur = await c.execute("INSERT INTO webhook_seen (event_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING event_id",
                              (event["event_id"],))
        fresh = await cur.fetchone() is not None
    if not fresh:
        return {"duplicate": True}
    case = await db.get_case(event["case_id"])
    if case and case["status"] == "parked":
        await request.app.state.redis.enqueue_job("resume_case", event["case_id"], {"event": "received"},
                                                  _job_id=f"resume-{event['event_id']}")
    await db.audit(event["case_id"], "wms_event", {"event_id": event["event_id"], "type": event["type"]})
    return {"duplicate": False}


# ---------------------------------------------------------------- human review (FR-13 to FR-15)

@app.get("/review/queue", dependencies=[Depends(reviewer_auth)])
async def review_queue(limit: int = 50):
    async with db.conn() as c:
        cur = await c.execute(
            "SELECT case_id, order_id, tier, escalation_reason, composite_confidence, updated_at, "
            "updated_at + interval '24 hours' AS sla_due FROM return_case WHERE status = 'awaiting_review' "
            "ORDER BY updated_at LIMIT %s", (limit,))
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


@app.get("/review/accepted", dependencies=[Depends(reviewer_auth)])
async def accepted_claims(limit: int = 500):
    """Claims whose latest decision grants a refund (full or partial), newest first. Read-only."""
    async with db.conn() as c:
        cur = await c.execute("""
            SELECT c.case_id, c.order_id, c.customer_id, c.claim->>'reason' AS claim_reason, c.tier, c.status,
                   c.composite_confidence, d.resolution, d.refund_amount, d.decided_by, d.rationale, d.lines,
                   d.created_at AS decided_at, c.resolved_at
              FROM return_case c
              JOIN LATERAL (SELECT * FROM decision d WHERE d.case_id = c.case_id
                             ORDER BY created_at DESC LIMIT 1) d ON true
             WHERE d.resolution <> 'deny'
             ORDER BY d.created_at DESC LIMIT %s""", (max(1, min(limit, 5000)),))
        return await cur.fetchall()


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
        cur = await c.execute("""
            SELECT count(*) AS cases,
                   count(*) FILTER (WHERE status = 'resolved' AND decided_by LIKE 'system:%%') AS auto_resolved,
                   count(*) FILTER (WHERE status = 'awaiting_review') AS awaiting_review,
                   count(*) FILTER (WHERE status = 'parked') AS parked,
                   count(*) FILTER (WHERE decided_by LIKE 'human:%%') AS human_decided,
                   round(avg(cost_usd)::numeric, 5) AS avg_cost_usd,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY seconds_to_resolve)
                       FILTER (WHERE decided_by LIKE 'system:%%') AS p95_auto_seconds
              FROM case_summary""")
        overall = await cur.fetchone()
        cur = await c.execute("""
            SELECT e.payload->>'segment' AS segment, count(*) AS decisions,
                   count(*) FILTER (WHERE d.resolution = 'deny') AS denials
              FROM case_summary d
              JOIN evidence e ON e.case_id = d.case_id AND e.source = 'history'
             WHERE d.resolution IS NOT NULL GROUP BY 1 ORDER BY 1""")
        by_segment = await cur.fetchall()
    return {"overall": overall, "denials_by_segment": by_segment}
