"""Transactional outbox (BR-05, FR-16): the decision, its side effects and the audit event
commit together or not at all. Nothing here calls an external system."""

from __future__ import annotations

from psycopg.types.json import Jsonb

from returnguard.config import get_settings
from returnguard.db import audit, conn
from returnguard.execution.effects import build_effects, decision_id
from returnguard.models import Decision


async def commit_decision(*, case_id: str, order_id: str, decision: Decision, decided_by: str,
                          policy_version: str, prompt_version: str | None, model_version: str | None,
                          received_lines: set[str], customer_message: dict | None = None,
                          customer_id: str | None = None) -> str:
    """customer_message: the validated outcome message ({subject, body, source}); queued as the last effect."""
    did = decision_id(case_id, decided_by, decision)
    effects = build_effects(case_id, order_id, did, decision, received_lines, customer_message, customer_id)
    shadow = get_settings().shadow_mode
    codes = sorted({ln.denial_reason_code for ln in decision.lines if ln.denial_reason_code})
    async with conn() as c, c.transaction():
        cur = await c.execute(
            "INSERT INTO decision (decision_id, case_id, resolution, refund_amount, lines, rationale, "
            "denial_reason_code, policy_version, prompt_version, model_version, decided_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (decision_id) DO NOTHING RETURNING decision_id",
            (did, case_id, decision.overall_resolution, decision.total_refund,
             Jsonb(decision.model_dump(mode="json")["lines"]), decision.overall_rationale,
             ",".join(codes) or None, policy_version, prompt_version, model_version, decided_by))
        first_time = await cur.fetchone() is not None
        for e in effects:
            await c.execute(
                "INSERT INTO outbox (idempotency_key, case_id, decision_id, step_no, effect_type, payload, status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (idempotency_key) DO NOTHING",
                (e["idempotency_key"], case_id, did, e["step_no"], e["effect_type"], Jsonb(e["payload"]),
                 "cancelled" if shadow else "pending"))
        await c.execute("UPDATE return_case SET status = %s, updated_at = now() WHERE case_id = %s",
                        ("resolved" if shadow else "executing", case_id))
        if first_time:
            await audit(case_id, "decision_committed",
                        {"decision_id": did, "decided_by": decided_by, "resolution": decision.overall_resolution,
                         "refund": decision.total_refund, "effects": [e["effect_type"] for e in effects],
                         "shadow_mode": shadow}, c)
    return did
