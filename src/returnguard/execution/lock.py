"""Per-order lock (BR-15, R-09): only one active decision per order.

A lease row rather than pg_advisory_lock: advisory locks die with the session, but a case can
hold its order across a 14-day park or a 24 h review. Expired leases can be taken over.
The refundable balance is still re-checked at execution, so a lost lease cannot double-refund.
"""

from __future__ import annotations

from datetime import timedelta

from returnguard.config import get_settings
from returnguard.db import audit, conn


async def acquire(order_id: str, case_id: str) -> bool:
    lease = timedelta(days=get_settings().lock_lease_days)
    async with conn() as c:
        cur = await c.execute(
            """
            INSERT INTO order_lock (order_id, case_id, expires_at) VALUES (%s, %s, now() + %s)
            ON CONFLICT (order_id) DO UPDATE
               SET case_id = EXCLUDED.case_id, acquired_at = now(), expires_at = EXCLUDED.expires_at
             WHERE order_lock.expires_at < now() OR order_lock.case_id = EXCLUDED.case_id
            RETURNING case_id
            """,
            (order_id, case_id, lease))
        got = await cur.fetchone()
    if got:
        await audit(case_id, "order_lock_acquired", {"order_id": order_id})
    return got is not None


async def release(order_id: str, case_id: str) -> None:
    async with conn() as c:
        await c.execute("DELETE FROM order_lock WHERE order_id = %s AND case_id = %s", (order_id, case_id))
    await audit(case_id, "order_lock_released", {"order_id": order_id})
