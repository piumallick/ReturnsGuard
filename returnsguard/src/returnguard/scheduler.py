"""Periodic jobs: park timeouts (14 days), review-SLA breaches (24 h), and embedding case
profiles for the reviewers' similar-past-cases search."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from arq import create_pool
from arq.connections import RedisSettings

from returnguard import db, precedents
from returnguard.config import get_settings
from returnguard.policy.loader import is_v4, load_policy

log = logging.getLogger("returnguard.scheduler")


def park_action(rules: dict, *, parked_at: datetime, accepted_at: datetime | None, now: datetime) -> str | None:
    """What a parked case needs now. Before policy v4 the 14 days run from filing whatever the carrier did.
    From v4 the carrier's acceptance scan stops that clock (TIMEOUT-14); the case then waits up to
    max_days_after_acceptance for the warehouse, after which a person decides (TRANSIT-LIMIT)."""
    wait = rules["item_wait"] if is_v4(rules) else None
    if accepted_at is None or wait is None:
        return "timeout" if now - parked_at >= timedelta(days=rules["park_timeout_days"]) else None
    return "transit_limit" if now - accepted_at >= timedelta(days=wait["max_days_after_acceptance"]) else None


async def tick(redis) -> None:
    rules = load_policy()
    now = datetime.now(UTC)
    async with db.conn() as c:
        cur = await c.execute(
            """SELECT c.case_id, c.parked_at, c.carrier_accepted_at, e.payload->>'policy_version' AS version
                 FROM return_case c LEFT JOIN evidence e ON e.evidence_id = c.case_id || ':policy'
                WHERE c.status = 'parked' AND c.parked_at IS NOT NULL""")
        parked = await cur.fetchall()

        cur = await c.execute(
            """SELECT c.case_id FROM return_case c
                WHERE c.status = 'awaiting_review' AND c.updated_at < now() - make_interval(hours => %s)
                  AND NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.case_id = c.case_id AND a.event = 'review_sla_breached')""",
            (rules["review_sla_hours"],))
        breached = [r["case_id"] for r in await cur.fetchall()]
        cur = await c.execute(
            """SELECT c.case_id, c.info_requested_at, e.payload->>'policy_version' AS version
                 FROM return_case c LEFT JOIN evidence e ON e.evidence_id = c.case_id || ':policy'
                WHERE c.status = 'awaiting_customer' AND c.info_requested_at IS NOT NULL""")
        asked = await cur.fetchall()
    expired = 0
    for r in parked:
        act = park_action(load_policy(r["version"]), parked_at=r["parked_at"], accepted_at=r["carrier_accepted_at"],
                          now=now)
        if act:
            expired += 1
            await redis.enqueue_job("resume_case", r["case_id"], {"event": act}, _job_id=f"{act}-{r['case_id']}")
    for r in asked:
        days = load_policy(r["version"])["loop_limits"]["reviewer_info_request"]["reply_days"]
        if now - r["info_requested_at"] >= timedelta(days=days):    # no reply: the reviewer decides on what is held
            await redis.enqueue_job("resume_case", r["case_id"], {"event": "reply_timeout"},
                                    _job_id=f"reply-timeout-{r['case_id']}")
    for case_id in breached:
        # Escalation target is an open BRD question; we record it and surface it on the dashboard.
        await db.audit(case_id, "review_sla_breached", {"sla_hours": rules["review_sla_hours"]})
    if expired or breached:
        log.info("park timeouts=%d sla breaches=%d", expired, len(breached))


async def index_precedents(every_s: int = 10) -> None:
    """Embed profiles saved by the executor (and any the review path failed to embed)."""
    while True:
        try:
            n, cost = await precedents.embed_pending()
            if n:
                log.info("indexed %d case profiles (cost $%.6f)", n, cost)
                continue  # more may be waiting
        except Exception:
            log.exception("precedent indexing failed")
        await asyncio.sleep(every_s)


async def run_ticks(redis, every_s: int = 60) -> None:
    while True:
        try:
            await tick(redis)
        except Exception:
            log.exception("scheduler tick failed")
        await asyncio.sleep(every_s)


async def main() -> None:
    redis = await create_pool(RedisSettings.from_dsn(get_settings().redis_url))
    await asyncio.gather(run_ticks(redis), index_precedents())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
