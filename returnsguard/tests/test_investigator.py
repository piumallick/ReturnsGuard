"""Abuse investigator: bounded tool loop, citation checks, one-way effect, fail-open, no future history."""

import asyncio
import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from returnguard import investigator as inv
from returnguard.config import get_settings
from returnguard.graph import build, nodes
from returnguard.llm.providers import FakeProvider, ToolCall, Turn
from returnguard.llm.router import LLMRouter, LLMUnavailable
from returnguard.models import InvestigationOut

DATA = Path(__file__).resolve().parents[1] / "data"
BEFORE = "2026-06-01T00:00:00Z"


def fake_router() -> LLMRouter:
    return LLMRouter(dataclasses.replace(get_settings(), llm_mode="fake"))


class StubSource:
    """One earlier not-received claim on an order the carrier shows delivered with proof."""
    def __init__(self, claims=None, delivered=True):
        self.claims = claims if claims is not None else [
            {"case_id": "RC1", "order_id": "O9", "requested_at": "2026-01-01T00:00:00Z", "order_delivered": True,
             "lines": [{"reason_code": "not_received", "inspected_condition": None, "inspection_notes": None}]}]
        self.delivered = delivered

    async def profile(self, customer_id, before):
        return {"claims_before": len(self.claims), "claims_per_order": 0.2, "orders_before": 5}

    async def prior_claims(self, customer_id, before, limit, reason):
        return json.loads(json.dumps(self.claims))[:limit]

    async def delivery(self, customer_id, order_id):
        return {"order_id": order_id, "delivered_at": "2026-01-02T00:00:00Z",
                "carrier_proof_of_delivery": self.delivered}


def _ctx(profile=None, lines=None):
    return inv.context(case_id="RC5", claim={"reason": "damaged", "order_id": "O5", "requested_at": BEFORE},
                       order={"delivered_at": "x", "carrier_proof_of_delivery": True},
                       decision={"lines": [{"refund_amount": 40.0}]}, lines=lines or [], profile=profile,
                       risk_score=0.1, risk_reasons=[], trigger_reasons=["1 earlier claim(s)"])


def _run(box, ctx, router=None):
    return asyncio.run((router or fake_router()).run_agent(
        "investigator", ctx, inv.TOOLS, box.call, InvestigationOut, max_turns=inv.MAX_TURNS,
        max_calls_per_turn=inv.MAX_CALLS_PER_TURN, timeout=10))


# ---------------------------------------------------------------- tools and history

@pytest.mark.skipif(not (DATA / "returns.csv").exists(), reason="dataset not generated")
def test_history_never_shows_later_claims_or_customer_notes():
    from returnguard.mocks.history import CustomerHistory
    h = CustomerHistory(DATA)
    cust = max(h.claims_by_customer, key=lambda c: len(h.claims_by_customer[c]))
    times = sorted(r["requested_at"] for r in h.claims_by_customer[cust])
    cut = datetime.fromisoformat(times[len(times) // 2].replace("Z", "+00:00"))
    claims = h.prior_claims(cust, cut, limit=20)
    assert claims and all(c["requested_at"] < times[len(times) // 2] for c in claims)
    assert h.profile(cust, cut)["claims_before"] == len([t for t in times if t < times[len(times) // 2]])
    assert "customer_note" not in json.dumps(claims)
    other = next(o for o, row in h.orders.items() if row["customer_id"] != cust)
    assert h.delivery_record(cust, other) is None   # only the customer's own orders


def test_contradiction_rules():
    assert inv.contradicts("damaged", "like_new") and inv.contradicts("not_as_described", "used")
    assert not inv.contradicts("damaged", "damaged") and not inv.contradicts("damaged", None)
    assert not inv.contradicts("wrong_item", "new")


def test_triggers_skip_unpaid_and_clean_cases():
    clean = [{"inspection_contradicts_claim": False, "inspection_notes": "sealed / unworn"}]
    assert inv.triggers(refund=0, claim_reason="damaged", risk_score=0.9, profile={"claims_before": 9},
                        lines=clean) == []
    assert inv.triggers(refund=30, claim_reason="damaged", risk_score=0.05, profile={"claims_before": 0},
                        lines=clean) == []
    tags = [{"inspection_contradicts_claim": True, "inspection_notes": "worn, tags reattached"}]
    why = inv.triggers(refund=30, claim_reason="damaged", risk_score=0.05, profile={"claims_before": 0}, lines=tags)
    assert any("contradicts" in w for w in why) and any("reattached" in w for w in why)


def test_the_investigator_never_sees_the_customer_note():
    ctx = _ctx()
    assert "note" not in json.dumps(ctx).replace("inspection_notes", "")
    assert "customer_note" not in inv.TOOLS.__repr__()


# ---------------------------------------------------------------- verdict checks

def _out(**kw):
    base = {"abuse_signal": "strong", "pattern": "wardrobing", "recommend_escalation": True, "summary": "s",
            "evidence": [{"fact": "f", "source": "T1"}]}
    return InvestigationOut.model_validate({**base, **kw})


def test_uncited_evidence_is_dropped_and_cannot_escalate():
    v = inv.verdict(_out(evidence=[{"fact": "made up", "source": "T7"}]), calls=[{"call_id": "T1"}])
    assert v["evidence"] == [] and v["uncited_evidence_dropped"] == 1 and v["escalate"] is False


def test_escalation_needs_a_signal_and_evidence():
    calls = [{"call_id": "T1"}]
    assert inv.verdict(_out(), calls)["escalate"] is True
    assert inv.verdict(_out(abuse_signal="none"), calls)["escalate"] is False
    assert inv.verdict(_out(recommend_escalation=False), calls)["escalate"] is False
    assert inv.verdict(_out(evidence=[{"fact": "f", "source": "context"}]), [])["escalate"] is True


# ---------------------------------------------------------------- the loop

def test_fake_loop_checks_deliveries_and_cites_real_calls():
    box = inv.ToolBox(StubSource(), "C1", BEFORE)
    res = _run(box, _ctx(profile={"claims_before": 1, "claims_per_order": 0.2}))
    assert [c["tool"] for c in box.calls] == ["prior_claims", "delivery_record"]
    assert [c["call_id"] for c in box.calls] == ["T1", "T2"]
    v = inv.verdict(res.obj, box.calls)
    assert v["escalate"] and v["pattern"] == "false_not_received" and v["evidence"][0]["source"] == "T2"


def test_fake_loop_clears_a_clean_history():
    box = inv.ToolBox(StubSource(claims=[]), "C1", BEFORE)
    v = inv.verdict(_run(box, _ctx(profile={"claims_before": 0})).obj, box.calls)
    assert v["escalate"] is False and v["abuse_signal"] == "none"


class Scripted(FakeProvider):
    """A provider that asks for tools forever, so the router must force submit on the last turn."""
    name = "scripted"

    def agent_start(self, system, user, context):
        return {"forced": [], "results": 0}

    async def agent_turn(self, *, model, state, tools, force_submit, timeout):
        state["forced"].append(force_submit)
        if force_submit:
            return Turn([ToolCall("s", "submit", {"abuse_signal": "none", "recommend_escalation": False})], 1, 1)
        return Turn([ToolCall(f"c{i}", "prior_claims", {"reason": None, "limit": 1}) for i in range(9)], 1, 1)

    def agent_results(self, state, results):
        state["results"] += len(results)
        state["last"] = results


def test_router_forces_submit_on_the_last_turn_and_caps_calls_per_turn():
    r = fake_router()
    p = Scripted()
    r.chain = {"frontier": [(p, "m")], "small": [(p, "m")]}
    box = inv.ToolBox(StubSource(claims=[]), "C1", BEFORE)
    res = _run(box, _ctx(), r)
    assert res.obj.recommend_escalation is False
    assert len(box.calls) == (inv.MAX_TURNS - 1) * inv.MAX_CALLS_PER_TURN   # extra calls are refused, not run


class Broken(FakeProvider):
    name = "broken"

    async def agent_turn(self, **kw):
        raise TimeoutError("provider down")


def test_router_fails_over_and_raises_when_every_provider_fails():
    r = fake_router()
    r.chain = {"frontier": [(Broken(), "a"), (FakeProvider(), "b")], "small": []}
    box = inv.ToolBox(StubSource(), "C1", BEFORE)
    res = _run(box, _ctx(), r)
    assert res.failover and res.model == "b"
    r.chain = {"frontier": [(Broken(), "a")], "small": []}
    with pytest.raises(LLMUnavailable):
        _run(inv.ToolBox(StubSource(), "C1", BEFORE), _ctx(), r)


# ---------------------------------------------------------------- the graph node: one-way, fail open

DECISION = {"lines": [{"return_line_id": "RC5-R1", "resolution": "full_refund", "refund_amount": 40.0,
                       "disposition": "restock", "rationale": "", "evidence_ids": []}],
            "overall_rationale": "", "self_rating": 0.9}


class StubClient:
    def __init__(self, src):
        self.src = src

    async def get_customer_profile(self, c, b):
        return await self.src.profile(c, b)

    async def get_prior_claims(self, c, b, limit, reason):
        return {"claims": await self.src.prior_claims(c, b, limit, reason)}

    async def get_delivery(self, c, o):
        return await self.src.delivery(c, o)


def _state():
    return {"case_id": "RC5", "route": "auto", "decision": json.loads(json.dumps(DECISION)), "risk_score": 0.1,
            "claim": {"customer_id": "C1", "order_id": "O5", "reason": "damaged", "requested_at": BEFORE},
            "policy": {"lines": [{"return_line_id": "RC5-R1", "reason_code": "damaged", "category": "home",
                                  "condition": "damaged"}]},
            "inspections": {}, "order": {"delivered_at": "x", "carrier_proof_of_delivery": True}}


@pytest.fixture
def wired(monkeypatch):
    audits = []

    async def audit(case_id, event, detail):
        audits.append((event, detail))

    monkeypatch.setattr(nodes, "get_settings", lambda: dataclasses.replace(get_settings(), abuse_investigator=True))
    monkeypatch.setattr(nodes.db, "audit", audit)
    monkeypatch.setattr(nodes, "read_client", lambda: StubClient(StubSource()))
    monkeypatch.setattr(nodes, "get_router", fake_router)
    return audits


def test_node_escalates_but_never_touches_the_decision(wired):
    state = _state()
    out = asyncio.run(nodes.investigate(state))
    assert out["route"] == "human" and "abuse investigation" in out["escalation_reasons"][0]
    assert set(out) <= {"investigation", "route", "escalation_reasons", "cost_usd", "versions"}
    assert state["decision"] == DECISION
    assert wired[0][0] == "abuse_investigation" and wired[0][1]["escalate"] is True
    assert all("result" not in c for c in wired[0][1]["tool_calls"])   # the audit keeps no tool data


def test_node_fails_open_when_the_ai_is_down(wired, monkeypatch):
    class Down:
        def estimate(self, *a):
            return 0.0

        async def run_agent(self, *a, **k):
            raise LLMUnavailable("both down")

    monkeypatch.setattr(nodes, "get_router", Down)
    out = asyncio.run(nodes.investigate(_state()))
    assert "route" not in out and out["investigation"]["status"] == "unavailable"


def test_node_is_off_by_default_and_skips_human_routes(monkeypatch):
    monkeypatch.setattr(nodes, "get_settings", lambda: dataclasses.replace(get_settings(), abuse_investigator=False))
    assert asyncio.run(nodes.investigate(_state())) == {}
    monkeypatch.setattr(nodes, "get_settings", lambda: dataclasses.replace(get_settings(), abuse_investigator=True))
    assert asyncio.run(nodes.investigate({**_state(), "route": "human"})) == {}


def test_graph_runs_the_investigator_between_the_gate_and_the_executor():
    assert build.after_gate({"route": "auto"}) == "investigate"
    assert build.after_gate({"route": "human"}) == "prepare_case_file"
    assert build.after_investigate({"route": "auto"}) == "executor"
    assert build.after_investigate({"route": "human"}) == "prepare_case_file"


def test_before_time_defaults_to_now():
    t = datetime.fromisoformat(inv.before_time({}).replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - t).total_seconds()) < 5


# ---------------------------------------------------------------- run alongside the votes

def test_speculation_only_when_nothing_but_confidence_could_escalate(monkeypatch):
    monkeypatch.setattr(nodes, "get_settings", lambda: dataclasses.replace(get_settings(), abuse_investigator=True))
    from returnguard.models import Decision
    from returnguard.policy.loader import load_policy
    rules = load_policy()
    d = Decision.model_validate(DECISION)
    base = {**_state(), "tier": 2, "policy": {"lines": [{"return_line_id": "RC5-R1", "condition": "damaged"}]}}
    assert nodes._speculate_investigation(base, d, rules) is True
    assert nodes._speculate_investigation({**base, "risk_score": 0.9}, d, rules) is False      # risk forces a person
    assert nodes._speculate_investigation({**base, "tier": 3}, d, rules) is False
    zero = Decision.model_validate({**DECISION, "lines": [{**DECISION["lines"][0], "refund_amount": 0.0,
                                                          "resolution": "deny", "denial_reason_code": "final_sale"}]})
    assert nodes._speculate_investigation(base, zero, rules) is False


def test_gate_runs_votes_and_investigation_together(monkeypatch, wired):
    async def slow_vote(state, task, ctx, out):
        await asyncio.sleep(0.15)
        return None, {}                                  # one vote attempt, then the loop stops

    async def slow_investigation(state, speculative=False):
        assert speculative
        await asyncio.sleep(0.3)
        return {"investigation": {"status": "done", "escalate": True, "pattern": "wardrobing",
                                  "abuse_signal": "strong"}, "cost_usd": 0.001}

    async def noop(*a, **k):
        return False

    monkeypatch.setattr(nodes, "_llm", slow_vote)
    monkeypatch.setattr(nodes, "_run_investigation", slow_investigation)
    monkeypatch.setattr(nodes.db, "set_case", noop)
    monkeypatch.setattr(nodes.db, "kill_switch_on", noop)
    state = {**_state(), "tier": 2, "attempts": 0, "evidence": {},
             "policy": {"lines": [{"return_line_id": "RC5-R1", "reason_code": "damaged", "condition": "damaged",
                                   "max_refundable": 40.0}], "order_refundable_balance": 40.0,
                        "total_max_refundable": 40.0}}
    import time
    t0 = time.perf_counter()
    out = asyncio.run(nodes.confidence_gate(state))
    assert time.perf_counter() - t0 < 0.42                 # together, not 0.15 + 0.3 in a row
    assert out["investigation"]["escalate"] and out["cost_usd"] >= 0.001
    assert "abuse" not in " ".join(out["escalation_reasons"])   # the gate itself never applies it


def test_investigate_node_applies_a_precomputed_verdict_without_running_again(wired, monkeypatch):
    async def never(*a, **k):
        raise AssertionError("must not run the investigation twice")

    monkeypatch.setattr(nodes, "_run_investigation", never)
    pre = {"status": "done", "escalate": True, "pattern": "false_not_received", "abuse_signal": "strong"}
    out = asyncio.run(nodes.investigate({**_state(), "investigation": pre}))
    assert out["route"] == "human" and "false not received" in out["escalation_reasons"][0]
    clear = asyncio.run(nodes.investigate({**_state(), "investigation": {"status": "not_triggered"}}))
    assert clear == {}
