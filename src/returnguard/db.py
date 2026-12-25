"""Postgres access (psycopg 3, async pool). Plain SQL, no ORM: every money-relevant statement is visible."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from returnguard.config import get_settings
from returnguard.guardrails.pii import mask_obj
from returnguard.policy.loader import load_policy, policy_versions

_pool: AsyncConnectionPool | None = None


async def get_pool() -> AsyncConnectionPool:
    global _pool
    if _pool is None:
        _pool = AsyncConnectionPool(get_settings().database_url, min_size=1, max_size=10, open=False,
                                    kwargs={"row_factory": dict_row, "autocommit": True})
        await _pool.open()
        await ensure_policy_rows()
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


@asynccontextmanager
async def conn():
    pool = await get_pool()
    async with pool.connection() as c:
        yield c


async def ensure_policy_rows() -> None:
    """Register every policy file, not only the active one: a case pinned to an older version
    still records decisions under it (BR-11)."""
    async with (await get_pool()).connection() as c:
        for version in policy_versions():
            rules = load_policy(version)
            await c.execute(
                "INSERT INTO policy_version (policy_version, rules, effective_from) VALUES (%s, %s, %s) "
                "ON CONFLICT (policy_version) DO NOTHING",
                (rules["policy_version"], Jsonb(rules), rules.get("effective_from", "2025-06-01")))


# ---------------------------------------------------------------- audit (append-only)

async def audit(case_id: str | None, event: str, detail: dict | None = None, c=None) -> None:
    sql = "INSERT INTO audit_log (case_id, event, detail) VALUES (%s, %s, %s)"
    args = (case_id, event, Jsonb(mask_obj(detail or {})))
    if c is not None:
        await c.execute(sql, args)
        return
    async with conn() as cx:
        await cx.execute(sql, args)


# ---------------------------------------------------------------- cases

async def create_case(case_id: str, claim: dict) -> bool:
    """Idempotent: re-submitting the same case_id returns False and changes nothing."""
    async with conn() as c, c.transaction():
        cur = await c.execute(
            "INSERT INTO return_case (case_id, order_id, customer_id, claim) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (case_id) DO NOTHING RETURNING case_id",
            (case_id, claim["order_id"], claim["customer_id"], Jsonb(claim)))
        if await cur.fetchone() is None:
            return False
        for n, line in enumerate(claim["lines"], start=1):
            await c.execute(
                "INSERT INTO return_line (return_line_id, case_id, line_id, qty, reason_code) "
                "VALUES (%s, %s, %s, %s, %s)",
                (f"{case_id}-R{n}", case_id, line["line_id"], line["qty"], line.get("reason_code") or claim["reason"]))
        await audit(case_id, "claim_received", {"channel": claim.get("channel"), "lines": len(claim["lines"])}, c)
    return True


async def get_case(case_id: str) -> dict | None:
    async with conn() as c:
        cur = await c.execute("SELECT * FROM return_case WHERE case_id = %s", (case_id,))
        return await cur.fetchone()


async def set_case(case_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols, vals = [], []
    for k, v in fields.items():
        cols.append(f"{k} = %s")
        vals.append(Jsonb(v) if isinstance(v, (dict, list)) else v)
    vals.append(case_id)
    async with conn() as c:
        await c.execute(f"UPDATE return_case SET {', '.join(cols)}, updated_at = now() WHERE case_id = %s", vals)


async def save_evidence(case_id: str, items: dict[str, dict]) -> None:
    async with conn() as c, c.transaction():
        for eid, ev in items.items():
            await c.execute(
                "INSERT INTO evidence (evidence_id, case_id, source, payload, stale, missing) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (evidence_id) DO UPDATE SET "
                "payload = EXCLUDED.payload, stale = EXCLUDED.stale, missing = EXCLUDED.missing, fetched_at = now()",
                (eid, case_id, ev["source"], Jsonb(ev.get("payload")), ev.get("stale", False), ev.get("missing", False)))


async def record_review(review_id: str, case_id: str, reviewer_id: str, action: str, edits: dict | None) -> None:
    async with conn() as c:
        await c.execute(
            "INSERT INTO human_review (review_id, case_id, reviewer_id, action, edits) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (review_id) DO NOTHING",
            (review_id, case_id, reviewer_id, action, Jsonb(edits) if edits else None))


# ---------------------------------------------------------------- settings / kill switch

async def kill_switch_on() -> bool:
    async with conn() as c:
        cur = await c.execute("SELECT value FROM settings WHERE key = 'kill_switch'")
        row = await cur.fetchone()
        return bool(row and (row["value"] is True or row["value"] == "true"))


async def set_kill_switch(on: bool, actor: str) -> None:
    async with conn() as c:
        await c.execute("UPDATE settings SET value = %s, updated_at = now() WHERE key = 'kill_switch'",
                        (Jsonb(on),))
    await audit(None, "kill_switch_changed", {"on": on, "actor": actor})


def dumps(obj) -> str:
    return json.dumps(obj, default=str)
