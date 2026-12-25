"""Agent worker (arq on Redis). Runs and resumes case graphs; state lives in Postgres checkpoints,
so any worker can pick up any case and a crashed worker loses nothing.

    arq returnguard.worker.WorkerSettings
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import ClassVar

import psycopg
from arq import Retry
from arq.connections import RedisSettings
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command

from returnguard import customer_message, db, review_memory
from returnguard.config import get_settings
from returnguard.execution.outbox import commit_decision
from returnguard.graph.build import build_graph
from returnguard.guardrails.validator import validate
from returnguard.models import ClaimIn, PolicyResult, ReviewAction
from returnguard.observability import setup_tracing, span
from returnguard.policy.loader import case_policy

log = logging.getLogger("returnguard.worker")
REQUEUE_DELAY_S = 30
CUSTOMER_EVENTS = {"customer_reply", "reply_timeout"}
CHECKPOINT_SETUP_LOCK = 0x52470001   # advisory-lock key for checkpointer migrations ("RG" + 1)


def _config(case_id: str) -> dict:
    return {"configurable": {"thread_id": case_id}}


async def startup(ctx):
    setup_tracing("returnguard-worker")
    await db.get_pool()
    saver_cm = AsyncPostgresSaver.from_conn_string(get_settings().database_url)
    ctx["saver_cm"] = saver_cm
    saver = await saver_cm.__aenter__()
    await _setup_checkpointer(saver)
    ctx["graph"] = build_graph(checkpointer=saver)


async def _setup_checkpointer(saver) -> None:
    """Run the checkpointer migrations under an advisory lock. setup() is not safe to run concurrently:
    two workers starting together both insert the same checkpoint_migrations row and one crashes.

    Poll with pg_try_advisory_lock rather than block in pg_advisory_lock: the migrations include
    CREATE INDEX CONCURRENTLY, which waits for every running statement to finish, so a worker blocked
    inside pg_advisory_lock would deadlock with the lock holder (Postgres does not detect this)."""
    async with await psycopg.AsyncConnection.connect(get_settings().database_url, autocommit=True) as conn:
        while not (await (await conn.execute("SELECT pg_try_advisory_lock(%s)",
                                             (CHECKPOINT_SETUP_LOCK,))).fetchone())[0]:
            await asyncio.sleep(0.5)
        try:
            await saver.setup()   # later workers see the migrations already applied and do nothing
        finally:
            await conn.execute("SELECT pg_advisory_unlock(%s)", (CHECKPOINT_SETUP_LOCK,))


async def shutdown(ctx):
    await ctx["saver_cm"].__aexit__(None, None, None)
    await db.close_pool()


async def process_case(ctx, case_id: str):
    case = await db.get_case(case_id)
    if case is None:
        log.error("unknown case %s", case_id)
        return
    claim = ClaimIn.model_validate(case["claim"]).model_dump(mode="json")
    with span("case.process", case_id=case_id):
        state = await ctx["graph"].ainvoke({"case_id": case_id, "claim": claim}, _config(case_id))
    if state.get("status") == "requeued" and not state.get("lock_acquired"):
        await db.set_case(case_id, status="received")
        raise Retry(defer=REQUEUE_DELAY_S)  # order locked by another case: try again later


async def resume_case(ctx, case_id: str, payload: dict):
    graph = ctx["graph"]
    snapshot = await graph.aget_state(_config(case_id))
    if snapshot.next:
        waiting = snapshot.next[0]
        customer_event = payload.get("event") in CUSTOMER_EVENTS
        if (("event" in payload and waiting != ("await_customer" if customer_event else "park"))
                or ("action" in payload and waiting != "hitl_review")):
            await db.audit(case_id, "resume_ignored", {"waiting_at": waiting, "payload_kind": list(payload)[:1]})
            return
        with span("case.resume", case_id=case_id, event=str(payload.get("event") or payload.get("action"))):
            await graph.ainvoke(Command(resume=payload), _config(case_id))
        return
    # The graph already finished (e.g. execution failed and was compensated): apply the reviewer's
    # decision directly, through the same validator and outbox.
    if "action" in payload:
        await _apply_post_execution_review(case_id, snapshot.values, payload)


async def _apply_post_execution_review(case_id: str, values: dict, payload: dict):
    action = ReviewAction.model_validate(payload)
    if action.action != "edit" or action.edited_decision is None or not values.get("policy"):
        await db.audit(case_id, "post_execution_review_ignored", {"action": action.action})
        return
    result = validate(action.edited_decision, PolicyResult.model_validate(values["policy"]),
                      values.get("evidence", {}), decided_by_human=True)
    if not result.ok:
        await db.set_case(case_id, escalation_reason="edit rejected: " + "; ".join(result.errors)[:900])
        return
    await commit_decision(case_id=case_id, order_id=values["claim"]["order_id"], decision=action.edited_decision,
                          decided_by=f"human:{action.reviewer_id}", policy_version=case_policy(values)["policy_version"],
                          prompt_version=None, model_version=None, received_lines=set(values.get("inspections", {})),
                          customer_message={**customer_message.template(case_id, action.edited_decision,
                                                                        customer_message.item_labels(values))
                                            .model_dump(mode="json"), "source": "template"},
                          customer_id=values["claim"].get("customer_id"))
    edited = action.edited_decision.model_dump(mode="json")
    digest = hashlib.sha256(json.dumps(edited, sort_keys=True).encode()).hexdigest()[:12]
    await review_memory.record(
        feedback_id=f"PX-{case_id}-{action.reviewer_id}-{digest}", case_id=case_id, source="post_execution_review",
        reviewer_id=action.reviewer_id, action="edit", claim_reason=values["claim"]["reason"],
        policy=values.get("policy"), tier=values.get("tier"), ai_lines=(values.get("decision") or {}).get("lines"),
        human_lines=edited["lines"], note=action.note, versions=values.get("versions"))


class WorkerSettings:
    functions: ClassVar[list] = [process_case, resume_case]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 20
    job_timeout = 300
    max_tries = 70          # lock requeues use Retry; each waits REQUEUE_DELAY_S (30 s): 70 tries outlast the 30-minute lock wait
