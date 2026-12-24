"""Key sentences of docs/policy.md about execution, the kill switch, locks and the scheduler, tied to
what the code does against a real Postgres.

The tests build a throwaway database, `returnguard_test` (or TEST_DATABASE_URL, whose name must end in
_test), from db/schema.sql, and never touch any other database. The payment, store and warehouse APIs
are a fake that records every call. Without a reachable Postgres the tests are skipped, unless
REQUIRE_TEST_DB is set (CI sets it).
"""

import ast
import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import psycopg
import pytest
from policy_doc import says
from psycopg import sql
from psycopg.rows import dict_row

from returnguard import db, scheduler
from returnguard.config import get_settings
from returnguard.execution import lock, outbox, relay
from returnguard.models import Decision, LineDecision
from returnguard.policy.loader import load_policy

ROOT = Path(__file__).resolve().parents[1]
TABLES = ("outbox", "decision", "human_review", "review_feedback", "evidence", "return_line", "return_case",
          "audit_log", "order_lock", "webhook_seen", "case_profile")


def _test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    return urlunsplit(urlsplit(get_settings().database_url)._replace(path="/returnguard_test"))


@pytest.fixture(scope="module")
def test_db():
    url = _test_url()
    parts = urlsplit(url)
    name = parts.path.lstrip("/")
    if not name.endswith("_test"):
        pytest.fail(f"refusing to use database '{name}': the test database's name must end in _test")
    try:
        admin = psycopg.connect(urlunsplit(parts._replace(path="/postgres")), autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        why = f"Postgres not reachable: {str(exc).splitlines()[0]}"
        if os.environ.get("REQUIRE_TEST_DB"):     # CI: a missing database is a failure, not a skip
            pytest.fail(why)
        pytest.skip(why)
    with admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    with psycopg.connect(url, autocommit=True) as c:
        c.execute((ROOT / "db" / "schema.sql").read_text(encoding="utf-8"))
    yield url
    with psycopg.connect(urlunsplit(parts._replace(path="/postgres")), autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def pg(test_db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", test_db)
    monkeypatch.setenv("SHADOW_MODE", "false")
    get_settings.cache_clear()
    db._pool = None
    with psycopg.connect(test_db, autocommit=True) as c:
        c.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        c.execute("UPDATE settings SET value = 'false'::jsonb WHERE key = 'kill_switch'")

    def query(q, *args):
        with psycopg.connect(test_db, autocommit=True, row_factory=dict_row) as c:
            cur = c.execute(q, args)
            return cur.fetchall() if cur.description else None

    yield query
    db._pool = None
    get_settings.cache_clear()


def run(coro):
    async def main():
        try:
            return await coro
        finally:
            await db.close_pool()
    return asyncio.run(main())


def http(status: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "http://payments.test")
    return httpx.HTTPStatusError(str(status), request=req, response=httpx.Response(status, request=req))


class Systems:
    """The store, payments and warehouse APIs. `fail` maps an effect to errors raised on its next calls."""

    def __init__(self, balance=1000.0, fail=None):
        self.balance, self.fail, self.calls = balance, fail or {}, []
        self.charge_extra: dict = {}     # e.g. {"bank_dispute_open": True}

    async def refundable_balance(self, order_id):
        return self.balance

    async def charge(self, order_id):
        return {"captured_amount": self.balance, "refunded_total": 0.0, **self.charge_extra}

    async def apply(self, effect_type, payload, key):
        if self.fail.get(effect_type):
            raise self.fail[effect_type].pop(0)
        self.calls.append((effect_type, key))

    @property
    def effects(self):
        return [e for e, _ in self.calls]


async def new_case(case_id="C1", order_id="O1", *, decided_by="system:tier2", amount=60.0, message=True,
                   policy_version="v3"):
    claim = {"case_id": case_id, "order_id": order_id, "customer_id": "CU1", "reason": "damaged",
             "lines": [{"line_id": f"{order_id}-L1", "qty": 1}]}
    await db.create_case(case_id, claim)
    assert await lock.acquire(order_id, case_id)
    dec = Decision(lines=[LineDecision(return_line_id=f"{case_id}-R1", resolution="full_refund", refund_amount=amount,
                                       disposition="liquidate", evidence_ids=[f"{case_id}:order"])])
    return await outbox.commit_decision(
        case_id=case_id, order_id=order_id, decision=dec, decided_by=decided_by, policy_version=policy_version,
        prompt_version=None, model_version=None, received_lines={f"{case_id}-R1"},
        customer_message={"subject": "Your return", "body": "Hello", "source": "template"} if message else None,
        customer_id="CU1")


async def drain(systems, rounds=20):
    """What the relay loop does, until nothing is ready."""
    for _ in range(rounds):
        kill = await db.kill_switch_on()
        async with db.conn() as c, c.transaction():
            cur = await c.execute(relay.CLAIM_SQL, {"kill": kill})
            batch = await cur.fetchall()
        if not batch:
            return
        for row in batch:
            await relay.process_row(systems, row)


def statuses(query, case_id="C1"):
    return {r["effect_type"]: r["status"] for r in query(
        "SELECT effect_type, status FROM outbox WHERE case_id = %s", case_id)}


def events(query, event):
    return query("SELECT case_id, detail FROM audit_log WHERE event = %s ORDER BY seq", event)


# ---------------------------------------------------------------- intake

def test_a_claim_submitted_twice_is_processed_once(pg):
    says("FR-01", "A claim submitted twice with the same case ID is processed once.")
    claim = {"order_id": "O1", "customer_id": "CU1", "reason": "damaged", "lines": [{"line_id": "O1-L1", "qty": 1}]}

    async def body():
        return await db.create_case("C1", claim), await db.create_case("C1", claim)

    assert run(body()) == (True, False)
    assert len(pg("SELECT 1 FROM return_case")) == 1 and len(pg("SELECT 1 FROM return_line")) == 1


# ---------------------------------------------------------------- execution

def test_steps_run_in_order_and_the_case_resolves(pg):
    says("EXEC-ORDER", "A decision becomes a fixed sequence of steps written in the same transaction as the decision "
                       "itself")
    says("EXEC-ORDER", "The message is sent only after the refund succeeded.")
    systems = Systems()

    async def body():
        await new_case()
        await drain(systems)

    run(body())
    assert systems.effects == ["set_disposition", "close_return", "refund", "notify_customer"]
    assert pg("SELECT status FROM return_case")[0]["status"] == "resolved"
    assert pg("SELECT * FROM order_lock") == []            # released when the case resolves


def test_the_balance_is_rechecked_before_paying_and_earlier_steps_are_undone(pg):
    says("R-09", "Just before a refund, the payment relay re-reads the order's refundable balance and never refunds "
                 "past it, even if the case was decided long before.")
    says("FR-17", "If a step fails permanently, the steps before the money step are undone in reverse order (reopen "
                  "the return, reset the disposition), later steps are cancelled, and the case goes to a person "
                  "with the error.")
    systems = Systems(balance=30.0)                        # another refund went out since the decision

    async def body():
        await new_case(amount=60.0)
        await drain(systems)

    run(body())
    assert systems.effects == ["set_disposition", "close_return", "reopen_return", "reset_disposition"]
    assert statuses(pg) == {"set_disposition": "done", "close_return": "done", "refund": "failed",
                            "notify_customer": "cancelled", "reopen_return": "compensated",
                            "reset_disposition": "compensated"}
    case = pg("SELECT status, escalation_reason FROM return_case")[0]
    assert case["status"] == "awaiting_review" and "exceeds current refundable balance" in case["escalation_reason"]


def test_a_failed_message_does_not_undo_the_refund(pg):
    says("FR-17", "If only the customer message fails, the refund stands and the failure is logged for follow-up.")
    systems = Systems(fail={"notify_customer": [http(422)]})

    async def body():
        await new_case()
        await drain(systems)

    run(body())
    assert "refund" in systems.effects and not any(e in systems.effects for e in ("reopen_return", "reset_disposition"))
    assert statuses(pg)["notify_customer"] == "failed"
    assert pg("SELECT status FROM return_case")[0]["status"] == "resolved"
    assert len(events(pg, "customer_notification_failed")) == 1


def test_temporary_failures_are_retried_with_backoff(pg):
    says("FR-17", "Temporary failures are retried with backoff.")
    systems = Systems(fail={"close_return": [http(503)]})

    async def body():
        await new_case()
        await drain(systems)
        return pg("SELECT status, attempts, next_attempt_at > now() AS later FROM outbox "
                  "WHERE effect_type = 'close_return'")[0]

    row = run(body())
    assert row == {"status": "pending", "attempts": 1, "later": True}
    assert systems.effects == ["set_disposition"]          # nothing after the failing step yet, nothing undone
    pg("UPDATE outbox SET next_attempt_at = now()")
    run(drain(systems))
    assert systems.effects == ["set_disposition", "close_return", "refund", "notify_customer"]


def test_exactly_once(pg):
    says("EXEC-ONCE", "so a retry or a crash never pays twice")
    systems = Systems()

    async def body():
        first, again = await new_case(), None
        dec = Decision(lines=[LineDecision(return_line_id="C1-R1", resolution="full_refund", refund_amount=60.0,
                                           disposition="liquidate", evidence_ids=["C1:order"])])
        again = await outbox.commit_decision(
            case_id="C1", order_id="O1", decision=dec, decided_by="system:tier2", policy_version="v3",
            prompt_version=None, model_version=None, received_lines={"C1-R1"},
            customer_message={"subject": "Your return", "body": "Hello", "source": "template"}, customer_id="CU1")
        await drain(systems)
        await drain(systems)
        return first, again

    first, again = run(body())
    assert first == again and len(pg("SELECT 1 FROM decision")) == 1 and len(pg("SELECT 1 FROM outbox")) == 4
    assert sorted(k for _, k in systems.calls) == sorted(r["idempotency_key"] for r in pg("SELECT * FROM outbox"))
    assert systems.effects.count("refund") == 1


def test_a_crashed_step_is_retried_with_the_same_key(pg):
    says("EXEC-ONCE", "Every external call carries an idempotency key")

    run(new_case())
    before = {r["effect_type"]: r["idempotency_key"] for r in pg("SELECT * FROM outbox")}

    async def body():
        async with db.conn() as c:
            await c.execute("UPDATE outbox SET status = 'in_flight', updated_at = now() - interval '3 minutes' "
                            "WHERE step_no = 1")
            await c.execute("UPDATE outbox SET status = 'in_flight' WHERE step_no = 2")
            await relay.reap_stuck(c)

    run(body())
    assert len(before) == 4
    assert statuses(pg)["set_disposition"] == "pending"    # stuck after a crash: back in the queue
    assert statuses(pg)["close_return"] == "in_flight"     # still within its 2 minutes
    assert {r["effect_type"]: r["idempotency_key"] for r in pg("SELECT * FROM outbox")} == before


def test_only_the_relay_holds_the_write_keys():
    says("EXEC-ONCE", "Only the payment relay holds the write keys; the AI workers can only read.")
    users = set()
    for path in (ROOT / "src" / "returnguard").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(isinstance(n, ast.Name) and n.id == "WriteClient" for n in ast.walk(tree)):
            users.add(str(path.relative_to(ROOT / "src" / "returnguard")))
    assert users == {"execution/relay.py"}               # defined in tools/clients.py, used only here


def test_shadow_mode_records_but_executes_nothing(pg, monkeypatch):
    says("SHADOW", "In shadow mode (`SHADOW_MODE=true`) decisions are made and recorded but no step is executed.")
    monkeypatch.setenv("SHADOW_MODE", "true")
    get_settings.cache_clear()
    systems = Systems()

    async def body():
        await new_case()
        await drain(systems)

    run(body())
    assert systems.calls == [] and len(pg("SELECT 1 FROM decision")) == 1
    assert set(statuses(pg).values()) == {"cancelled"}


# ---------------------------------------------------------------- kill switch

def test_the_kill_switch_holds_back_system_decisions(pg):
    says("R-07", "the payment relay only runs decisions approved by a person and compensations. Turning it on or off "
                 "is recorded with who did it.")
    systems = Systems()

    async def body():
        system_did = await new_case("C1", "O1")
        await new_case("C2", "O2", decided_by="human:rev1")
        await db.set_kill_switch(True, "ops:sam")
        await drain(systems)
        # a system decision that already failed: its compensation still runs
        async with db.conn() as c:
            await c.execute("UPDATE outbox SET status = 'done' WHERE case_id = 'C1' AND step_no = 1")
            await c.execute("UPDATE outbox SET status = 'cancelled' WHERE case_id = 'C1' AND step_no > 1")
            await c.execute("INSERT INTO outbox (idempotency_key, case_id, decision_id, step_no, effect_type, payload) "
                            "VALUES ('undo-1', 'C1', %s, 11, 'reset_disposition', '{}')", (system_did,))
        await drain(systems)

    run(body())
    c2 = {r["idempotency_key"] for r in pg("SELECT idempotency_key FROM outbox WHERE case_id = 'C2'")}
    assert {k for _, k in systems.calls} == c2 | {"undo-1"}
    assert [e["detail"]["actor"] for e in events(pg, "kill_switch_changed")] == ["ops:sam"]


def test_kill_switch_and_dispute_are_read_again_just_before_paying(pg):
    says("EXEC-RECHECK", "Immediately before any money step the payment relay reads three things again: the order's "
                         "refundable balance, its bank-dispute status and the kill switch.")
    says("EXEC-RECHECK", "if the kill switch is on at that moment nothing is paid and a person decides.")

    async def attempt(systems, *, decided_by, flip):
        await new_case(decided_by=decided_by, policy_version="v4.1")
        for _ in range(20):
            async with db.conn() as c, c.transaction():
                batch = await (await c.execute(relay.CLAIM_SQL, {"kill": await db.kill_switch_on()})).fetchall()
            if not batch:
                return
            if any(r["effect_type"] == "refund" for r in batch):
                await flip()                  # the switch changes after the refund was queued and claimed
            for row in batch:
                await relay.process_row(systems, row)

    async def kill_on():
        await db.set_kill_switch(True, "ops:sam")

    async def nothing():
        return None

    # a system decision: the switch went on after approval, so nothing is paid and the case goes to a person
    systems = Systems()
    run(attempt(systems, decided_by="system:tier1", flip=kill_on))
    assert "refund" not in systems.effects and "notify_customer" not in systems.effects
    case = pg("SELECT status, escalation_reason FROM return_case")[0]
    assert case["status"] == "awaiting_review" and "kill switch is on" in case["escalation_reason"]
    assert systems.effects[-2:] == ["reopen_return", "reset_disposition"]       # earlier steps undone (FR-17)

    # an open bank dispute stops a system decision the same way (PAY-CB-04)
    pg("TRUNCATE outbox, decision, return_line, return_case, audit_log, order_lock RESTART IDENTITY CASCADE")
    pg("UPDATE settings SET value = 'false'::jsonb WHERE key = 'kill_switch'")
    systems = Systems()
    systems.charge_extra = {"bank_dispute_open": True}
    run(attempt(systems, decided_by="system:tier2", flip=nothing))
    assert "refund" not in systems.effects
    assert "open bank dispute" in pg("SELECT escalation_reason FROM return_case")[0]["escalation_reason"]

    # a person's decision is not stopped by the dispute: the reviewer saw it when deciding
    pg("TRUNCATE outbox, decision, return_line, return_case, audit_log, order_lock RESTART IDENTITY CASCADE")
    systems = Systems()
    systems.charge_extra = {"bank_dispute_open": True}
    run(attempt(systems, decided_by="human:rev1", flip=nothing))
    assert systems.effects.count("refund") == 1

    # v3 decisions finish on v3: no kill-switch or dispute re-check was part of that policy
    pg("TRUNCATE outbox, decision, return_line, return_case, audit_log, order_lock RESTART IDENTITY CASCADE")
    systems = Systems()
    systems.charge_extra = {"bank_dispute_open": True}
    run(new_case(policy_version="v3"))
    run(drain(systems))
    assert systems.effects.count("refund") == 1


# ---------------------------------------------------------------- locks

def test_one_case_per_order_and_the_lease_outlasts_a_park(pg):
    says("LOCK-ORDER", "A case takes a lease lock on its order before gathering evidence and keeps it through any "
                       "park or review.")
    assert get_settings().lock_lease_days > load_policy()["park_timeout_days"]

    async def body():
        out = [await lock.acquire("O1", "C1"), await lock.acquire("O1", "C2"), await lock.acquire("O1", "C1")]
        async with db.conn() as c:
            await c.execute("UPDATE order_lock SET expires_at = now() - interval '1 second'")
        return [*out, await lock.acquire("O1", "C2")]

    assert run(body()) == [True, False, True, True]        # an expired lease can be taken over
    assert pg("SELECT case_id FROM order_lock")[0]["case_id"] == "C2"


# ---------------------------------------------------------------- scheduler

class Queue:
    def __init__(self):
        self.jobs = []

    async def enqueue_job(self, name, *args, **kw):
        self.jobs.append((name, *args))
        return object()         # arq returns a Job when queued (None when the job id already exists)


def test_a_claim_whose_job_was_lost_is_queued_again(pg):
    queue = Queue()      # not a policy rule, so no says(): this is the intake safety net

    async def body():
        old, busy = scheduler.RECEIVED_STALE_S + 60, scheduler.PROCESSING_STALE_S + 60
        # (case, status, seconds since it was last touched)
        for cid, status, age in (("OLD", "received", old), ("NEW", "received", 5), ("RUNNING", "processing", old),
                                 ("DEAD", "processing", busy), ("REVIEW", "awaiting_review", busy)):
            await db.create_case(cid, {"order_id": f"O-{cid}", "customer_id": "CU1", "reason": "damaged",
                                       "lines": [{"line_id": "L1", "qty": 1}]})
            async with db.conn() as c:
                await c.execute("UPDATE return_case SET status = %s, updated_at = now() - make_interval(secs => %s) "
                                "WHERE case_id = %s", (status, age, cid))
        await scheduler.tick(queue)

        class Dup:                  # the job still exists in Redis: arq refuses a second one
            async def enqueue_job(self, *a, **kw):
                return None
        await scheduler.requeue_stuck(Dup(), ["OLD"])

    run(body())
    # OLD: saved, never picked up. DEAD: stopped part-way. Not NEW or RUNNING (recently touched: a worker may hold
    # them) and not REVIEW (waiting for a person is normal).
    assert sorted(queue.jobs) == [("process_case", "DEAD"), ("process_case", "OLD")]
    assert sorted(e["case_id"] for e in events(pg, "intake_requeued")) == ["DEAD", "OLD"]   # the duplicate is not audited


def test_cases_past_the_review_deadline_are_flagged_once(pg):
    says("SLA-24", "A case waiting for review should be decided within 24 hours (see the values table). Cases past "
                   "the deadline are flagged by the scheduler.")
    hours = load_policy()["review_sla_hours"]

    async def body():
        for cid, age in (("C1", hours + 1), ("C2", hours - 1)):
            await db.create_case(cid, {"order_id": f"O-{cid}", "customer_id": "CU1", "reason": "damaged",
                                       "lines": [{"line_id": "L1", "qty": 1}]})
            async with db.conn() as c:
                await c.execute("UPDATE return_case SET status = 'awaiting_review', "
                                "updated_at = now() - make_interval(hours => %s) WHERE case_id = %s", (age, cid))
        await scheduler.tick(Queue())
        await scheduler.tick(Queue())

    run(body())
    assert [e["case_id"] for e in events(pg, "review_sla_breached")] == ["C1"]


def test_a_parked_case_times_out_after_the_park_timeout(pg):
    says("TIMEOUT-14", "If the item has not reached the warehouse within the park timeout (14 days)")
    days = load_policy()["park_timeout_days"]
    queue = Queue()

    async def body():
        for cid, age in (("C1", days + 1), ("C2", days - 1)):
            await db.create_case(cid, {"order_id": f"O-{cid}", "customer_id": "CU1", "reason": "damaged",
                                       "lines": [{"line_id": "L1", "qty": 1}]})
            async with db.conn() as c:
                await c.execute("UPDATE return_case SET status = 'parked', "
                                "parked_at = now() - make_interval(days => %s) WHERE case_id = %s", (age, cid))
        await scheduler.tick(queue)

    run(body())
    assert queue.jobs == [("resume_case", "C1", {"event": "timeout"})]


def test_the_carrier_scan_and_the_transit_limit_decide_what_happens_to_a_parked_case(pg):
    says("TRANSIT-LIMIT", "With no acceptance scan by day 14 the claim is denied as `item_not_returned`")
    queue = Queue()

    async def body():
        # (case, days parked, carrier scan day, policy version the case is pinned to)
        for cid, parked, scan, version in (("A", 15, None, "v4.1"), ("B", 20, 5, "v4.1"), ("C", 36, 5, "v4.1"),
                                           ("D", 15, 5, "v3")):
            await db.create_case(cid, {"order_id": f"O-{cid}", "customer_id": "CU1", "reason": "damaged",
                                       "lines": [{"line_id": "L1", "qty": 1}]})
            await db.save_evidence(cid, {f"{cid}:policy": {"evidence_id": f"{cid}:policy", "source": "policy",
                                                           "payload": {"policy_version": version}}})
            async with db.conn() as c:
                await c.execute(
                    "UPDATE return_case SET status = 'parked', parked_at = now() - make_interval(days => %s), "
                    "carrier_accepted_at = CASE WHEN %s::int IS NULL THEN NULL "
                    "ELSE now() - make_interval(days => %s - %s::int) END WHERE case_id = %s",
                    (parked, scan, parked, scan if scan is not None else 0, cid))
        await scheduler.tick(queue)

    run(body())
    # A: never scanned, past 14 days: timeout. B: scanned, only 15 days in transit: keeps waiting.
    # C: 31 days since the scan: a person decides. D: a v3 case ignores the scan and times out at 14 days.
    assert sorted(queue.jobs, key=lambda j: j[1]) == [("resume_case", "A", {"event": "timeout"}),
                                                       ("resume_case", "C", {"event": "transit_limit"}),
                                                       ("resume_case", "D", {"event": "timeout"})]


def test_a_reviewer_may_ask_the_customer_once_and_the_customer_has_7_days(pg):
    says("LOOP-LIMITS", "A reviewer may ask the customer for more information once per case; the customer has 7 days "
                        "to reply, after which the reviewer decides on the evidence already held.")
    from returnguard.graph import nodes
    from returnguard.models import ReviewAction
    ask = ReviewAction(reviewer_id="rev1", action="request_info", note="Which side is the damage on?")
    state = {"case_id": "C1", "policy_version": "v4.1"}
    queue = Queue()

    async def body():
        await db.create_case("C1", {"order_id": "O1", "customer_id": "CU1", "reason": "damaged",
                                    "lines": [{"line_id": "O1-L1", "qty": 1}]})
        first = await nodes._ask_customer(state, ask)
        again = await nodes._ask_customer({**state, "info_requested": True}, ask)
        empty = await nodes._ask_customer(state, ask.model_copy(update={"note": " "}))
        old = await nodes._ask_customer({**state, "policy_version": "v3"}, ask)
        await scheduler.tick(queue)                      # asked just now: nothing due
        async with db.conn() as c:
            await c.execute("UPDATE return_case SET info_requested_at = now() - interval '7 days' WHERE case_id = 'C1'")
        await scheduler.tick(queue)
        return first, again, empty, old

    first, again, empty, old = run(body())
    assert first["awaiting_info"] and first["info_requested"] and not first["review_errors"]
    assert "already asked once" in again["review_errors"][0] and "write the question" in empty["review_errors"][0]
    assert "policy v4.1" in old["review_errors"][0]
    case = pg("SELECT status, info_question FROM return_case")[0]
    assert case == {"status": "awaiting_customer", "info_question": "Which side is the damage on?"}
    assert queue.jobs == [("resume_case", "C1", {"event": "reply_timeout"})]


def test_policy_vectors_live_in_pgvector_and_search_runs_there(pg, monkeypatch):
    """docs/policy.md sections are embedded once into policy_section; a rebuild re-embeds only changes,
    and the nearest-section query runs in Postgres."""
    from returnguard import policy_rag as rag
    from returnguard.llm.embeddings import FakeEmbedder

    class Counting(FakeEmbedder):
        calls = 0

        async def embed(self, texts):
            Counting.calls += len(texts)
            return await super().embed(texts)

    monkeypatch.setenv("POLICY_VECTOR_STORE", "pgvector")
    get_settings.cache_clear()
    monkeypatch.setattr(rag, "get_embedder", lambda: Counting())
    n = len(rag.document.sections())

    async def go():
        rag._index = None
        await rag.get_index()
        first = Counting.calls
        rag._index = None
        await rag.get_index()                      # unchanged document: no section re-embedded
        again = Counting.calls - first
        hits, _ = await rag.search("how long to send back headphones?", version="v3", k=5)
        q = "how long to send back headphones?"
        mem = rag.PolicyIndex(rag._index.doc_hash, rag._index.sections,
                              (await Counting().embed([x.search_text for x in rag._index.sections])).vectors,
                              Counting.model)
        qv = (await Counting().embed([q])).vectors[0]
        same = [h.section.id for h in mem.search(q, qv, version="v3", k=8)] == [h.section.id for h in
                                                                          (await rag.search(q, version="v3", k=8))[0]]
        return first, again, hits, same

    first, again, hits, same = run(go())
    assert same, "pgvector and in-memory search must rank alike"
    rag._index = None
    assert first == n and again == 0
    assert pg("SELECT count(*) AS n FROM policy_section")[0]["n"] == n
    assert hits and any(h.semantic is not None for h in hits)
    assert all(h.section.min_version <= 3 for h in hits)

    async def forced_index():
        # On a fresh database Postgres may pick the HNSW index, which returns only 40 candidates whatever the LIMIT.
        # Make a plain scan very unattractive and check every section still comes back.
        idx = rag._index or (await rag.get_index())[0]
        async with db.conn() as c:
            await c.execute("SET enable_seqscan = off")
            got = await rag._nearest((await Counting().embed(["headphones"])).vectors[0], Counting.model, "v4.1", c=c)
        return len(got), len([x for x in idx.sections if x.min_version <= 4.1])

    got, expected = run(forced_index())
    assert got == expected > 40, "the nearest-section query must return every section, not the index's top 40"
