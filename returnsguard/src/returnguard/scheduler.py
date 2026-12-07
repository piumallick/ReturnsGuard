"""Periodic jobs: park timeouts (14 days), review-SLA breaches (24 h), and embedding case
profiles for the reviewers' similar-past-cases search."""

from __future__ import annotations

import asyncio
import logging

from arq import create_pool
from arq.connections import RedisSettings

from returnguard import db, precedents
from returnguard.config import get_settings
from returnguard.policy.loader import load_policy

log = logging.getLogger("returnguard.scheduler")


async def tick(redis) -> None:
    rules = load_policy()
    async with db.conn() as c:
        cur = await c.execute(
            "SELECT case_id FROM return_case WHERE status = 'parked' AND parked_at < now() - make_interval(days => %s)",
            (rules["park_timeout_days"],))
        expired = [r["case_id"] for r in await cur.fetchall()]
        cur = await c.execute(
            """SELECT c.case_id FROM return_case c
                WHERE c.status = 'awaiting_review' AND c.updated_at < now() - make_interval(hours => %s)
                  AND NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.case_id = c.case_id AND a.event = 'review_sla_breached')""",
            (rules["review_sla_hours"],))
        breached = [r["case_id"] for r in await cur.fetchall()]
    for case_id in expired:
        await redis.enqueue_job("resume_case", case_id, {"event": "timeout"}, _job_id=f"timeout-{case_id}")
    for case_id in breached:
        # Escalation target is an open BRD question; we record it and surface it on the dashboard.
        await db.audit(case_id, "review_sla_breached", {"sla_hours": rules["review_sla_hours"]})
    if expired or breached:
        log.info("park timeouts=%d sla breaches=%d", len(expired), len(breached))


async def index_precedents(every_s: int = 10) -> None:
    """Embed profiles saved by the executor (and any the review path failed to embed)."""
    while True:
        try:
            n, cost = await precedents.embed_pending()
            if n:
                log.info("indexed %d case profiles (cost $%.6f)", n, cost)
                continue  # more may be waiting
        except Exception:  # noqa: BLE001
            log.exception("precedent indexing failed")
        await asyncio.sleep(every_s)


async def run_ticks(redis, every_s: int = 60) -> None:
    while True:
        try:
            await tick(redis)
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        await asyncio.sleep(every_s)


async def main() -> None:
    redis = await create_pool(RedisSettings.from_dsn(get_settings().redis_url))
    await asyncio.gather(run_ticks(redis), index_precedents())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
