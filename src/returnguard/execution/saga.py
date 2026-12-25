"""Saga compensation (FR-17). Called when a step fails permanently.

Steps before the money step are undone in reverse order (reopen the return, reset the
disposition); any later steps are cancelled; the case goes to a human with the error.
"""

from __future__ import annotations

from psycopg.types.json import Jsonb

from returnguard.db import audit
from returnguard.execution.effects import COMPENSATION, idempotency_key


async def compensate(c, case_id: str, decision_id: str, failed_key: str, error: str) -> None:
    await c.execute("UPDATE outbox SET status = 'failed', last_error = %s, updated_at = now() "
                    "WHERE idempotency_key = %s", (error[:500], failed_key))
    await c.execute("UPDATE outbox SET status = 'cancelled', updated_at = now() "
                    "WHERE decision_id = %s AND status = 'pending'", (decision_id,))
    cur = await c.execute("SELECT * FROM outbox WHERE decision_id = %s AND status = 'done' AND step_no < 10 "
                          "ORDER BY step_no DESC", (decision_id,))
    done = await cur.fetchall()
    step = 10
    for row in done:
        reverse = COMPENSATION.get(row["effect_type"])
        if not reverse:
            continue  # nothing reversible (a completed refund is never auto-reversed)
        step += 1
        key = idempotency_key(case_id, decision_id, reverse, row["idempotency_key"])
        await c.execute(
            "INSERT INTO outbox (idempotency_key, case_id, decision_id, step_no, effect_type, payload) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (key, case_id, decision_id, step, reverse, Jsonb(row["payload"])))
    await c.execute(
        "UPDATE return_case SET status = 'awaiting_review', escalation_reason = %s, updated_at = now() "
        "WHERE case_id = %s", (f"execution failed: {error[:200]}", case_id))
    await audit(case_id, "saga_compensation_started",
                {"decision_id": decision_id, "failed": failed_key, "error": error[:300],
                 "compensations": step - 10}, c)
