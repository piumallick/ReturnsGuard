"""Outbox relay: the ONLY process holding write keys (A13, A16).

Loop:
  1. claim ready rows with FOR UPDATE SKIP LOCKED (safe with several replicas); a row is ready
     when every earlier step of the same decision is finished
  2. before a refund, re-read the refundable balance (R-09); never refund past it
  3. call the external API with the row's Idempotency-Key
  4. success -> done; retryable error -> back off; permanent error -> saga compensation
  5. when a decision's steps are all done -> case resolved, release the order lock
The customer message (notify_customer) is the last step, so it is sent only after the refund
succeeded. If it fails permanently the refund is NOT undone: the failure is logged for follow-up.
A reaper returns rows stuck 'in_flight' after a crash to 'pending'; the idempotency key makes
the repeat call harmless.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from returnguard import db
from returnguard.execution import lock
from returnguard.execution.saga import compensate
from returnguard.observability import setup_tracing, span
from returnguard.policy.loader import load_policy
from returnguard.tools.breaker import CircuitOpen
from returnguard.tools.clients import WriteClient

log = logging.getLogger("returnguard.relay")
MAX_ATTEMPTS = 5
FINISHED = ("done", "compensated", "cancelled", "failed")

CLAIM_SQL = """
WITH ready AS (
  SELECT o.idempotency_key
    FROM outbox o
   WHERE o.status = 'pending' AND o.next_attempt_at <= now()
     AND NOT EXISTS (
       SELECT 1 FROM outbox p
        WHERE p.decision_id = o.decision_id AND p.step_no < o.step_no
          AND p.status NOT IN ('done', 'compensated', 'cancelled', 'failed'))
     -- R-07: with the kill switch on, only human-approved decisions and compensations run
     AND (%(kill)s = false OR o.step_no > 10 OR EXISTS (
       SELECT 1 FROM decision d WHERE d.decision_id = o.decision_id AND d.decided_by LIKE 'human:%%'))
   ORDER BY o.created_at, o.step_no
   FOR UPDATE SKIP LOCKED
   LIMIT 10)
UPDATE outbox SET status = 'in_flight', attempts = attempts + 1, updated_at = now()
  FROM ready WHERE outbox.idempotency_key = ready.idempotency_key
RETURNING outbox.*
"""

def recheck_stops(rules: dict, *, decided_by: str, kill_switch: bool, dispute_open: bool) -> list[str]:
    """Policy v4 (EXEC-RECHECK, R-09, PAY-CB-04): just before money moves, read the kill switch and the bank-dispute
    status again. If either now blocks automatic payment, nothing is paid and a person decides. A decision a
    person made is not stopped: the reviewer already knew about the dispute, and R-07 lets approved decisions run."""
    checks = rules.get("execution_recheck", {}).get("before_any_money_step", [])
    if decided_by.startswith("human:"):
        return []
    out = []
    if "kill_switch" in checks and kill_switch:
        out.append("the kill switch is on: nothing is paid and a person decides (R-07, R-09)")
    if "bank_dispute_status" in checks and dispute_open:
        out.append("the order has an open bank dispute: nothing is paid and a person decides (PAY-CB-04)")
    return out


async def _recheck(client: WriteClient, row: dict) -> float:
    """The last look before a refund: balance (R-09, all versions), then kill switch and dispute (v4+)."""
    charge = await client.charge(row["payload"]["order_id"])
    async with db.conn() as c:
        cur = await c.execute("SELECT decided_by, policy_version FROM decision WHERE decision_id = %s",
                              (row["decision_id"],))
        dec = await cur.fetchone()
    if dec:
        try:
            rules = load_policy(dec["policy_version"])
        except FileNotFoundError:
            rules = {}
        stops = recheck_stops(rules, decided_by=dec["decided_by"] or "", kill_switch=await db.kill_switch_on(),
                              dispute_open=bool(charge.get("bank_dispute_open")))
        if stops:
            raise ValueError("; ".join(stops))
    return round(float(charge["captured_amount"]) - float(charge["refunded_total"])
                 - float(charge.get("bank_reversed_total", 0.0)), 2)


def _permanent(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (400, 403, 404, 409, 422)


async def process_row(client: WriteClient, row: dict) -> None:
    key, case_id = row["idempotency_key"], row["case_id"]
    with span("relay.effect", case_id=case_id, effect=row["effect_type"], step=row["step_no"]):
        try:
            if row["effect_type"] == "refund":
                balance = await _recheck(client, row)
                if row["payload"]["amount"] > balance + 0.005:
                    raise ValueError(f"refund {row['payload']['amount']} exceeds current refundable balance {balance}")
            await client.apply(row["effect_type"], row["payload"], key)
        except Exception as exc:  # noqa: BLE001
            await on_failure(row, exc)
            if row["effect_type"] == "notify_customer":
                await maybe_finalize(row["decision_id"], case_id)
            return
    async with db.conn() as c, c.transaction():
        new_status = "compensated" if row["step_no"] > 10 else "done"
        await c.execute("UPDATE outbox SET status = %s, updated_at = now() WHERE idempotency_key = %s",
                        (new_status, key))
        await db.audit(case_id, "effect_applied", {"effect": row["effect_type"], "key": key,
                                                   "amount": row["payload"].get("amount")}, c)
        if row["effect_type"] == "notify_customer":
            await db.audit(case_id, "customer_notified", {"subject": row["payload"].get("subject"),
                                                          "source": row["payload"].get("source")}, c)
    await maybe_finalize(row["decision_id"], case_id)


async def on_failure(row: dict, exc: Exception) -> None:
    err = f"{type(exc).__name__}: {exc}"[:500]
    permanent = isinstance(exc, ValueError) or _permanent(exc) or row["attempts"] >= MAX_ATTEMPTS
    async with db.conn() as c, c.transaction():
        if permanent and row["effect_type"] == "notify_customer":
            # The money and system changes already succeeded; never roll them back over a message.
            await c.execute("UPDATE outbox SET status = 'failed', last_error = %s, updated_at = now() "
                            "WHERE idempotency_key = %s", (err, row["idempotency_key"]))
            await db.audit(row["case_id"], "customer_notification_failed", {"error": err}, c)
        elif permanent and row["step_no"] < 10:
            await compensate(c, row["case_id"], row["decision_id"], row["idempotency_key"], err)
        elif permanent:
            await c.execute("UPDATE outbox SET status = 'failed', last_error = %s WHERE idempotency_key = %s",
                            (err, row["idempotency_key"]))
            await db.audit(row["case_id"], "compensation_failed", {"key": row["idempotency_key"], "error": err}, c)
        else:
            delay = 2 ** min(row["attempts"], 6) if not isinstance(exc, CircuitOpen) else 30
            await c.execute(
                "UPDATE outbox SET status = 'pending', last_error = %s, next_attempt_at = now() + make_interval(secs => %s) "
                "WHERE idempotency_key = %s", (err, delay, row["idempotency_key"]))
    log.warning("effect %s failed (%s): %s", row["effect_type"], "permanent" if permanent else "retry", err)


async def maybe_finalize(decision_id: str, case_id: str) -> None:
    async with db.conn() as c:
        cur = await c.execute("SELECT status, step_no, effect_type FROM outbox WHERE decision_id = %s",
                              (decision_id,))
        rows = await cur.fetchall()
        # A failed customer message does not block resolution: the refund itself went through.
        if not rows or any(r["status"] not in FINISHED for r in rows) or any(
                r["status"] == "failed" and r["effect_type"] != "notify_customer" for r in rows):
            return
        if any(r["step_no"] > 10 for r in rows):
            return  # compensated; the case is with a human
        cur = await c.execute("SELECT order_id, status FROM return_case WHERE case_id = %s", (case_id,))
        case = await cur.fetchone()
        if case["status"] == "resolved":
            return
        cur = await c.execute("SELECT denial_reason_code, resolution, refund_amount FROM decision WHERE decision_id = %s",
                              (decision_id,))
        dec = await cur.fetchone()
        await c.execute("UPDATE return_case SET status = 'resolved', resolved_at = now(), updated_at = now() "
                        "WHERE case_id = %s", (case_id,))
    await db.audit(case_id, "case_resolved", {"resolution": dec["resolution"], "refund": float(dec["refund_amount"]),
                                              "denial_codes": [x for x in (dec["denial_reason_code"] or "").split(",") if x]})
    await lock.release(case["order_id"], case_id)


async def reap_stuck(c) -> None:
    await c.execute("UPDATE outbox SET status = 'pending', updated_at = now() "
                    "WHERE status = 'in_flight' AND updated_at < now() - interval '2 minutes'")


async def run_forever(poll_seconds: float = 1.0) -> None:
    setup_tracing("returnguard-relay")
    client = WriteClient()
    log.info("outbox relay started")
    ticks = 0
    while True:
        kill = await db.kill_switch_on()
        async with db.conn() as c, c.transaction():
            if ticks % 30 == 0:
                await reap_stuck(c)
            cur = await c.execute(CLAIM_SQL, {"kill": kill})
            rows = await cur.fetchall()
        for row in rows:
            await process_row(client, row)
        ticks += 1
        if not rows:
            await asyncio.sleep(poll_seconds)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_forever())
