"""Graph nodes (A7). Each node does one job and returns only the state keys it changes.

Business logic lives in policy/, guardrails/ and execution/; nodes only wire it to I/O.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from langgraph.types import interrupt

from returnguard import customer_message, db, investigator, precedents, review_memory
from returnguard.config import get_settings
from returnguard.execution import lock
from returnguard.execution.outbox import commit_decision
from returnguard.guardrails import budget, confidence, injection
from returnguard.guardrails.pii import mask
from returnguard.guardrails.validator import validate, validate_customer_message
from returnguard.llm.router import CaseFileOut, LLMUnavailable, get_router
from returnguard.models import (
    ClaimIn,
    CustomerMessage,
    Decision,
    InjectionVerdict,
    IntakeFacts,
    InvestigationOut,
    PolicyResult,
    ResampleVote,
    ReviewAction,
)
from returnguard.observability import span
from returnguard.policy import engine, tiers
from returnguard.policy.loader import case_policy, is_v4
from returnguard.tools.clients import ReadClient

log = logging.getLogger("returnguard.graph")
_read_client: ReadClient | None = None
STALE_AFTER = timedelta(hours=72)


def read_client() -> ReadClient:
    global _read_client
    if _read_client is None:
        _read_client = ReadClient()
    return _read_client


def _claim(state) -> ClaimIn:
    return ClaimIn.model_validate(state["claim"])


def _lines(state) -> list[dict]:
    claim = state["claim"]
    return [{"return_line_id": f"{state['case_id']}-R{n}", "line_id": ln["line_id"], "qty": ln["qty"],
             "reason_code": ln.get("reason_code") or claim["reason"]} for n, ln in enumerate(claim["lines"], start=1)]


def cost_cap(state) -> float:
    """The per-case AI cost cap: from policy v4 the hard cap in the policy file ($0.15), before it the setting."""
    rules = case_policy(state)
    return float(rules["budget"]["hard_cap_per_case"]) if is_v4(rules) else get_settings().case_cost_cap_usd


async def _llm(state, task: str, context: dict, out_model):
    """One LLM call with the per-case budget check. Returns (result | None, state updates)."""
    router = get_router()
    try:
        budget.check(state.get("cost_usd", 0.0), cost_cap(state), router.estimate(task, context))
    except budget.BudgetExceeded as exc:
        return None, {"budget_exceeded": True, "escalation_reasons": [str(exc)]}
    try:
        with span(f"llm.{task}", case_id=state["case_id"]) as sp:
            res = await router.run(task, context, out_model)
            if sp is not None:
                sp.set_attribute("llm.model", res.model)
                sp.set_attribute("llm.cost_usd", res.cost_usd)
                sp.set_attribute("llm.failover", res.failover)
                sp.set_attribute("llm.prompt_version", res.prompt_version)
        return res, {"cost_usd": res.cost_usd, "versions": {f"{task}_prompt": res.prompt_version,
                                                             f"{task}_model": res.model}}
    except LLMUnavailable as exc:
        await db.audit(state["case_id"], "llm_unavailable", {"task": task, "error": str(exc)[:300]})
        return None, {"llm_unavailable": True, "escalation_reasons": [f"AI unavailable for {task}: human-only mode"]}


# ---------------------------------------------------------------- 1. intake

async def intake(state):
    if state.get("facts"):
        return {}  # idempotent on re-runs (e.g. after a lock requeue)
    claim = _claim(state)
    await db.set_case(state["case_id"], status="processing")
    note = claim.customer_note
    hits = injection.detect(note)
    ctx = {"claim_reason": claim.reason.value, "customer_note": note, "line_count": len(claim.lines)}
    (facts_res, u1), (inj_res, u2) = await asyncio.gather(
        _llm(state, "intake", ctx, IntakeFacts), _llm(state, "injection", ctx, InjectionVerdict))
    updates = {"cost_usd": u1.get("cost_usd", 0) + u2.get("cost_usd", 0),
               "versions": {**u1.get("versions", {}), **u2.get("versions", {})}}
    for u in (u1, u2):
        for k in ("llm_unavailable", "budget_exceeded"):
            if u.get(k):
                updates[k] = True
        updates.setdefault("escalation_reasons", []).extend(u.get("escalation_reasons", []))
    if facts_res is not None:
        facts = facts_res.obj
    else:
        facts = IntakeFacts(claimed_issue=claim.reason, sanitized_summary=injection.sanitize(note))
    flagged = bool(hits) or facts.manipulation_detected or bool(inj_res and inj_res.obj.is_manipulation)
    if flagged:
        facts.manipulation_detected = True
        facts.sanitized_summary = injection.sanitize(facts.sanitized_summary or note)
        await db.audit(state["case_id"], "manipulation_flagged", {"patterns": hits[:5]})
    updates.update(facts=facts.model_dump(mode="json"), manipulation_flagged=flagged, status="processing")
    return updates


# ---------------------------------------------------------------- 2. lock

def lock_wait_exceeded(rules: dict, started: str | None, now: datetime) -> bool:
    """LOOP-LIMITS (policy v4): a claim waits at most 30 minutes for the order lock, then a person decides."""
    if not is_v4(rules) or not started:
        return False
    return now - datetime.fromisoformat(started) >= timedelta(minutes=rules["loop_limits"]["order_lock_wait"]["max_minutes"])


async def acquire_order_lock(state):
    if state.get("lock_acquired"):
        return {}
    got = await lock.acquire(state["claim"]["order_id"], state["case_id"])
    if not got:
        now = datetime.now(UTC)
        started = state.get("lock_wait_started") or now.isoformat()
        if lock_wait_exceeded(case_policy(state), started, now):
            why = "the order lock was not free after 30 minutes (LOOP-LIMITS)"
            await db.audit(state["case_id"], "order_lock_wait_exceeded", {"order_id": state["claim"]["order_id"]})
            return {"lock_acquired": False, "status": "processing", "fatal": why, "escalation_reasons": [why]}
        await db.audit(state["case_id"], "requeued_order_locked", {"order_id": state["claim"]["order_id"]})
        return {"lock_acquired": False, "status": "requeued", "lock_wait_started": started}
    # Overwrite a "requeued" left by an earlier attempt: park interrupts before it returns a status,
    # and a stale "requeued" made the worker retry a parked case until it gave up, still holding the lock.
    return {"lock_acquired": True, "status": "processing"}


# ---------------------------------------------------------------- 3. evidence fan-out

async def gather_context(state):
    case_id, claim = state["case_id"], state["claim"]
    rc = read_client()
    results = await asyncio.gather(
        rc.get_order(claim["order_id"]), rc.get_charge(claim["order_id"]), rc.get_inspections(case_id),
        rc.get_return_history(claim["customer_id"]), return_exceptions=True)
    names = ["order", "charge", "inspection", "history"]
    now = datetime.now(UTC)
    evidence: dict[str, dict] = {}
    payloads = {}
    for name, res in zip(names, results):
        failed = isinstance(res, Exception) or res is None
        payloads[name] = None if failed else res
        if name == "inspection":
            continue
        as_of = engine.parse_ts((res or {}).get("as_of")) if not failed else None
        evidence[f"{case_id}:{name}"] = {"evidence_id": f"{case_id}:{name}", "source": name,
                                         "payload": None if failed else res, "missing": failed,
                                         "stale": bool(as_of and now - as_of > STALE_AFTER)}
    inspections = {}
    for item in (payloads["inspection"] or {}).get("inspections", []):
        inspections[item["return_line_id"]] = item
        eid = f"{case_id}:inspection:{item['return_line_id']}"
        # FR-05: an inspection without a condition code is incomplete and cannot support a refund (R-05)
        evidence[eid] = {"evidence_id": eid, "source": "inspection", "payload": item,
                         "missing": not item.get("condition"), "stale": False}
    rules = case_policy(state)  # a resumed case keeps the version it started with
    evidence[f"{case_id}:policy"] = {"evidence_id": f"{case_id}:policy", "source": "policy",
                                     "payload": {"policy_version": rules["policy_version"]}}
    await db.save_evidence(case_id, evidence)

    updates = {"evidence": evidence, "order": payloads["order"] or {}, "charge": payloads["charge"] or {},
               "inspections": inspections, "policy_version": rules["policy_version"]}
    if payloads["order"] is None or payloads["charge"] is None:
        updates["fatal"] = "order or payment record unavailable"
        updates["escalation_reasons"] = ["order or payment evidence missing (FR-05)"]
        return updates
    pending = [ln["return_line_id"] for ln in _lines(state)
               if ln["reason_code"] != "not_received" and ln["return_line_id"] not in inspections]
    if isinstance(results[2], Exception):
        updates["fatal"] = "warehouse unavailable"
        updates["escalation_reasons"] = ["warehouse evidence unavailable (FR-05)"]
    updates["pending_lines"] = pending
    return updates


# ---------------------------------------------------------------- 4. pause for the item

PARK_HUMAN = {
    "transit_limit": "the parcel is not at the warehouse 30 days after the carrier's acceptance scan (TRANSIT-LIMIT)",
    "lost": "the carrier reports the parcel lost after accepting it (TRANSIT-LIMIT)",
}

async def park(state):
    await db.set_case(state["case_id"], status="parked", parked_at=datetime.now(UTC),
                      cost_usd=round(state.get("cost_usd", 0.0), 6))  # a parked case may never finalize
    await db.audit(state["case_id"], "parked_awaiting_receipt", {"lines": state.get("pending_lines", [])})
    resume = interrupt({"waiting_for": "warehouse_receipt", "lines": state.get("pending_lines", [])})
    event = (resume or {}).get("event", "received")
    await db.set_case(state["case_id"], status="processing")
    await db.audit(state["case_id"], "resumed", {"event": event})
    out = {"park_result": event, "status": "processing"}
    if event in ("transit_limit", "lost"):
        out["escalation_reasons"] = [PARK_HUMAN[event]]
    return out


async def close_not_received(state):
    """14-day timeout: the item never reached the warehouse. Objective fact -> deny, no refund."""
    lines = [{"return_line_id": ln["return_line_id"], "resolution": "deny", "refund_amount": 0.0,
              "disposition": "none", "denial_reason_code": "item_not_returned",
              "rationale": "Item not received by the warehouse within 14 days.", "evidence_ids": []}
             for ln in _lines(state)]
    return {"decision": {"lines": lines, "overall_rationale": "Closed: item not returned.", "self_rating": 1.0},
            "decided_by": "system:timeout", "route": "auto"}


# ---------------------------------------------------------------- 5. risk + policy

async def risk_score(state):
    case_id = state["case_id"]
    try:
        res = await read_client().get_risk(case_id, state["claim"]["customer_id"])
    except Exception:  # noqa: BLE001
        res = None
    ev = {"evidence_id": f"{case_id}:risk", "source": "risk", "payload": res, "missing": res is None}
    if res is None:
        return {"risk_score": None, "risk_unavailable": True, "risk_reasons": [], "evidence": {ev["evidence_id"]: ev},
                "escalation_reasons": ["risk service unavailable: medium risk, human review (FR-06)"]}
    reasons = [r.strip() for r in str(res.get("top_reasons", "")).split(";") if r.strip()]
    return {"risk_score": float(res["risk_score"]), "risk_unavailable": False, "risk_reasons": reasons,
            "evidence": {ev["evidence_id"]: ev}}


async def policy_engine(state):
    claim = _claim(state)
    case_id = state["case_id"]
    eids = {"order": f"{case_id}:order", "charge": f"{case_id}:charge"}
    eids.update({f"inspection:{rl}": f"{case_id}:inspection:{rl}" for rl in state.get("inspections", {})})
    try:
        result = engine.evaluate(
            claim_reason=claim.reason.value, claim_lines=_lines(state), case_id=case_id,
            order=state["order"], charge=state["charge"], inspections=state.get("inspections", {}),
            rules=case_policy(state), requested_at=claim.requested_at, evidence_ids=eids)
    except ValueError as exc:
        return {"fatal": str(exc), "escalation_reasons": [f"policy engine: {exc}"]}
    mismatch = engine.note_mismatch(case_policy(state), claim.reason.value, (state.get("facts") or {}).get("claimed_issue"))
    if mismatch:
        result.ambiguity_reasons.append(mismatch)
        result.unambiguous = False
    return {"policy": result.model_dump(mode="json")}


async def tier_router(state):
    s = get_settings()
    policy = PolicyResult.model_validate(state["policy"])
    t = tiers.route_tier(policy=policy, risk_score=state.get("risk_score"),
                         risk_unavailable=state.get("risk_unavailable", False), kill_switch=await db.kill_switch_on(),
                         rules=case_policy(state), claim_reason=state["claim"]["reason"],
                         proof_of_delivery=bool(state["order"].get("carrier_proof_of_delivery")),
                         manipulation=bool(state.get("manipulation_flagged")))
    tier = t.tier
    if state.get("park_result") in PARK_HUMAN:       # a lost or overdue parcel is never denied automatically
        tier, t.reasons = 3, [PARK_HUMAN[state["park_result"]]]
    if tier == 1 and s.eval_no_fast_path:
        tier = 2
    await db.set_case(state["case_id"], tier=tier)
    await db.audit(state["case_id"], "tier_routed", {"tier": tier, "reasons": t.reasons})
    out = {"tier": tier, "attempts": 0, "validation_errors": []}
    if tier == 3:
        out["escalation_reasons"] = t.reasons
    return out


# ---------------------------------------------------------------- 6. propose

async def propose_deterministic(state):
    policy = PolicyResult.model_validate(state["policy"])
    return {"decision": engine.deterministic_decision(policy), "decided_by": "system:tier1"}


def _case_context(state) -> dict:
    policy = state["policy"]
    pod = bool(state["order"].get("carrier_proof_of_delivery"))
    lines = [{**ln, "proof_of_delivery": pod} for ln in policy["lines"]]
    return {"policy_version": policy.get("policy_version"), "intake_facts": state.get("facts", {}),
            "claim_reason": state["claim"]["reason"], "lines": lines,
            "order_refundable_balance": policy["order_refundable_balance"],
            "total_max_refundable": policy["total_max_refundable"],
            "ambiguity_reasons": policy.get("ambiguity_reasons", []),
            "risk": {"score": state.get("risk_score"), "reasons": state.get("risk_reasons", [])},
            "evidence": [{"evidence_id": e["evidence_id"], "source": e["source"]}
                         for e in state.get("evidence", {}).values() if not e.get("missing")]}


async def reasoner(state):
    s = get_settings()
    if s.eval_rules_only:  # baseline B1
        policy = PolicyResult.model_validate(state["policy"])
        return {"decision": engine.deterministic_decision(policy), "decided_by": "system:rules_only"}
    ctx = _case_context(state)
    if state.get("validation_errors"):
        ctx["validator_errors"] = state["validation_errors"]
        ctx["previous_proposal"] = state.get("decision")
    res, updates = await _llm(state, "reasoner", ctx, Decision)
    if res is None:
        return {**updates, "decision": None}
    return {**updates, "decision": res.obj.model_dump(mode="json"), "decided_by": f"system:tier{state['tier']}"}


# ---------------------------------------------------------------- 7. validate + gate

async def validator(state):
    if not state.get("decision"):
        return {"validation_failed": True}
    decision = Decision.model_validate(state["decision"])
    if get_settings().eval_no_validator:  # ablation only
        return {"validation_errors": [], "validation_failed": False}
    result = validate(decision, PolicyResult.model_validate(state["policy"]), state.get("evidence", {}))
    if result.ok:
        return {"validation_errors": [], "validation_failed": False}
    attempts = state.get("attempts", 0) + 1
    await db.audit(state["case_id"], "validation_failed", {"attempt": attempts, "errors": result.errors[:10]})
    failed = attempts > get_settings().max_validation_retries or state.get("tier") == 1
    out = {"validation_errors": result.errors, "attempts": attempts, "validation_failed": failed}
    if failed:
        out["escalation_reasons"] = [f"validation failed: {result.errors[0]}"]
    return out


VOTE_TASKS = ("resample", "resample_alt")


def _speculate_investigation(state, decision: Decision, rules: dict) -> bool:
    """Start the investigation before the confidence score is known only when nothing else could send the
    case to a person: it pays a refund and no hard rule (tier, risk, amount, denial, ...) already applies."""
    if not get_settings().abuse_investigator or decision.total_refund <= 0:
        return False
    hard = tiers.human_required(
        decision=decision, tier=state["tier"], risk_score=state.get("risk_score"),
        risk_unavailable=state.get("risk_unavailable", False), confidence=1.0,
        validation_failed=state.get("validation_failed", False), kill_switch=False,
        budget_exceeded=state.get("budget_exceeded", False), rules=rules, policy_lines=state["policy"]["lines"],
        human_reasons=state["policy"].get("human_reasons"))
    return not hard


async def confidence_gate(state):
    s = get_settings()
    rules = case_policy(state)
    decision = Decision.model_validate(state["decision"])
    policy = state["policy"]
    needs_insp = [ln["return_line_id"] for ln in policy["lines"] if ln.get("reason_code") != "not_received"]
    ev_score = confidence.evidence_completeness(state.get("evidence", {}), needs_insp)
    updates: dict = {}
    votes: list[dict] = []
    if state["tier"] == 2 and not s.eval_no_self_consistency:
        ctx = _case_context(state)

        async def run_votes():
            # Alternate two differently-worded prompts so the votes are less likely to share one blind spot.
            for i in range(s.self_consistency_samples):
                res, u = await _llm(state, VOTE_TASKS[i % len(VOTE_TASKS)], ctx, ResampleVote)
                if res is None:
                    updates.update({k: v for k, v in u.items() if k != "escalation_reasons"})
                    break
                updates["cost_usd"] = updates.get("cost_usd", 0) + u["cost_usd"]
                updates.setdefault("versions", {}).update(u.get("versions", {}))
                votes.append(res.obj.as_vote())

        if _speculate_investigation(state, decision, rules):
            # Start the abuse investigation now, alongside the votes, so it adds little time. Its result is
            # applied by the investigate node only if the gate routes the case to auto.
            _, inv = await asyncio.gather(run_votes(), _run_investigation(state, speculative=True))
            updates["investigation"] = inv["investigation"]
            updates["cost_usd"] = updates.get("cost_usd", 0) + inv.get("cost_usd", 0)
            updates.setdefault("versions", {}).update(inv.get("versions", {}))
        else:
            await run_votes()
    max_by_line = {ln["return_line_id"]: float(ln["max_refundable"]) for ln in policy["lines"]}
    agreement = 1.0 if state["tier"] == 1 else confidence.consistency(decision, votes, max_by_line)
    if is_v4(rules):
        score, parts = confidence.composite_v4(
            evidence_score=ev_score, consistency_score=agreement,
            validation_passed=not state.get("validation_failed", False),
            weights=rules["confidence"]["weights"])
    else:
        score, parts = confidence.composite(
            evidence_score=ev_score, validation_attempts=state.get("attempts", 0),
            consistency_score=agreement, self_rating=decision.self_rating)
    reasons = tiers.human_required(
        decision=decision, tier=state["tier"], risk_score=state.get("risk_score"),
        risk_unavailable=state.get("risk_unavailable", False), confidence=score,
        validation_failed=state.get("validation_failed", False), kill_switch=await db.kill_switch_on(),
        budget_exceeded=state.get("budget_exceeded", False) or updates.get("budget_exceeded", False), rules=rules,
        policy_lines=policy["lines"], human_reasons=policy.get("human_reasons"))
    route = "human" if reasons else "auto"
    await db.set_case(state["case_id"], composite_confidence=score)
    await db.audit(state["case_id"], "confidence_gate", {"score": score, "parts": parts, "route": route,
                                                          "reasons": reasons, "votes": len(votes)})
    return {**updates, "confidence": score, "confidence_parts": parts, "route": route,
            "escalation_reasons": reasons}


# ---------------------------------------------------------------- 7b. abuse investigation

async def investigate(state):
    """One-way check before an automatic payout (investigator.py). It can send the case to a person;
    it never changes the decision. Off unless ABUSE_INVESTIGATOR=on. On Tier 2 the gate usually started
    the investigation alongside its votes; this node then only applies the result."""
    s = get_settings()
    if not s.abuse_investigator or state.get("route") != "auto" or not state.get("decision"):
        return {}
    out: dict = {}
    v = state.get("investigation")
    if v is None:
        out = await _run_investigation(state)
        v = out.get("investigation") or {}
    if v.get("escalate"):
        out["route"] = "human"
        out["escalation_reasons"] = [(f"abuse investigation: possible {v['pattern'].replace('_', ' ')} "
                                      f"({v['abuse_signal']} signal); a person must decide")]
    return out


async def _run_investigation(state, *, speculative: bool = False) -> dict:
    """Trigger check, then the agent. Returns state updates: investigation, cost_usd, versions.
    Never routes: the caller decides what the verdict means for this case."""
    s = get_settings()
    case_id, claim = state["case_id"], state["claim"]
    decision = Decision.model_validate(state["decision"])
    before = investigator.before_time(claim)
    source = investigator.ApiSource(read_client())
    try:
        profile = await source.profile(claim["customer_id"], before)
    except Exception:  # noqa: BLE001  no profile: the other triggers still apply
        profile = None
    lines = investigator.current_lines(state["policy"], state.get("inspections", {}))
    why = investigator.triggers(refund=decision.total_refund, claim_reason=claim["reason"],
                                risk_score=state.get("risk_score"), profile=profile, lines=lines)
    if not why:
        return {"investigation": {"status": "not_triggered"}}
    ctx = investigator.context(case_id=case_id, claim=claim, order=state.get("order", {}),
                               decision=state["decision"], lines=lines, profile=profile,
                               risk_score=state.get("risk_score"), risk_reasons=state.get("risk_reasons", []),
                               trigger_reasons=why)
    router = get_router()
    try:
        budget.check(state.get("cost_usd", 0.0), cost_cap(state), router.estimate("investigator", ctx) * 3)
    except budget.BudgetExceeded as exc:
        await db.audit(case_id, "abuse_investigation", {"status": "skipped_budget", "error": str(exc)})
        return {"investigation": {"status": "skipped_budget"}}
    box = investigator.ToolBox(source, claim["customer_id"], before)
    try:
        with span("llm.investigator", case_id=case_id):
            res = await router.run_agent("investigator", ctx, investigator.TOOLS, box.call, InvestigationOut,
                                         max_turns=investigator.MAX_TURNS,
                                         max_calls_per_turn=investigator.MAX_CALLS_PER_TURN,
                                         timeout=s.investigator_timeout_seconds)
    except LLMUnavailable as exc:
        # Fail open: the case goes on exactly as it would have without the investigator.
        await db.audit(case_id, "abuse_investigation", {"status": "unavailable", "error": str(exc)[:300],
                                                        "tool_calls": investigator.audit_calls(box.calls)})
        return {"investigation": {"status": "unavailable"}}
    v = {**investigator.verdict(res.obj, box.calls), "triggers": why, "model": res.model}
    await db.audit(case_id, "abuse_investigation", {**{k: v[k] for k in ("escalate", "abuse_signal", "pattern",
                                                                          "uncited_evidence_dropped", "triggers")},
                                                    "speculative": speculative,
                                                    "tool_calls": investigator.audit_calls(box.calls)})
    return {"investigation": v, "cost_usd": res.cost_usd,
            "versions": {"investigator_prompt": res.prompt_version, "investigator_model": res.model}}


# ---------------------------------------------------------------- 8. human review

async def prepare_case_file(state):
    reasons = list(dict.fromkeys(state.get("escalation_reasons", [])))  # de-duplicate, keep order
    summary = None
    u: dict = {}
    if not state.get("llm_unavailable") and state.get("policy"):
        ctx = {**_case_context(state), "escalation_reasons": reasons, "proposal": state.get("decision")}
        res, u = await _llm(state, "case_file", ctx, CaseFileOut)
        summary = res.obj.summary if res else None
    if summary is None:
        summary = (f"Claim: {state['claim']['reason']}. Escalated: {'; '.join(reasons) or 'n/a'}. "
                   f"AI summary unavailable; see evidence and policy facts.")
    case_file = {"summary": summary, "escalation_reasons": reasons, "proposal": state.get("decision"),
                 "policy": state.get("policy"), "risk": {"score": state.get("risk_score"),
                                                          "reasons": state.get("risk_reasons", [])},
                 "confidence": state.get("confidence"), "confidence_parts": state.get("confidence_parts"),
                 "manipulation_flagged": state.get("manipulation_flagged", False),
                 "intake_facts": state.get("facts"), "tier": state.get("tier"),
                 "investigation": state.get("investigation")}
    await db.set_case(state["case_id"], status="awaiting_review", case_file=case_file,
                      escalation_reason="; ".join(reasons)[:1000])
    await db.audit(state["case_id"], "escalated_to_human", {"reasons": reasons})
    extra_cost = u.get("cost_usd", 0.0) + await _index_for_review(state)
    # The case now waits at hitl_review and may never reach finalize, so persist the spend here too.
    await db.set_case(state["case_id"], cost_usd=round(state.get("cost_usd", 0.0) + extra_cost, 6))
    out = {"case_file": summary, "status": "awaiting_review", "route": "human", "cost_usd": extra_cost}
    if u.get("versions"):
        out["versions"] = u["versions"]
    return out


async def _index_for_review(state) -> float:
    """Profile and embed the case now so the reviewer's similar-cases panel works at once.
    Reviewer aid only: a failure here never blocks the case, the scheduler retries the embedding."""
    try:
        if not await precedents.save_profile(state):
            return 0.0
        _n, cost = await precedents.embed_pending([state["case_id"]])
        return cost
    except Exception as exc:  # noqa: BLE001
        log.warning("precedent indexing failed for %s: %s", state["case_id"], exc)
        return 0.0


async def hitl_review(state):
    payload = interrupt({"case_id": state["case_id"], "review_errors": state.get("review_errors", [])})
    action = ReviewAction.model_validate(payload)
    review_id = f"RV-{state['case_id']}-{len(state.get('review_errors', []))}-{action.action}-{action.reviewer_id}"
    await db.record_review(review_id, state["case_id"], action.reviewer_id, action.action,
                           action.edited_decision.model_dump(mode="json") if action.edited_decision else None)
    await db.audit(state["case_id"], "human_review", {"reviewer": action.reviewer_id, "action": action.action})
    who = f"human:{action.reviewer_id}"
    if action.action == "request_info":
        return await _ask_customer(state, action)
    if action.action == "reject":
        lines = [{"return_line_id": ln["return_line_id"], "resolution": "deny", "refund_amount": 0.0,
                  "disposition": "restock" if ln["return_line_id"] in state.get("inspections", {}) else "none",
                  "denial_reason_code": "reviewer_rejected", "rationale": action.note or "Rejected by reviewer.",
                  "evidence_ids": []} for ln in _lines(state)]
        await _remember_review(state, review_id, action, lines)
        return {"decision": {"lines": lines, "overall_rationale": action.note, "self_rating": 1.0},
                "decided_by": who, "review_errors": [], "route": "auto"}
    if not state.get("policy"):
        # Without order/payment evidence there is nothing to validate a refund against (R-01, R-05).
        return {"review_errors": [("order or payment evidence is missing: only 'reject' is possible; "
                                   "or retry the case once the systems are back")]}
    decision = action.edited_decision if action.action == "edit" else (
        Decision.model_validate(state["decision"]) if state.get("decision") else None)
    if decision is None:
        return {"review_errors": ["no proposal to approve; edit to create a decision"]}
    result = validate(decision, PolicyResult.model_validate(state["policy"]), state.get("evidence", {}),
                      decided_by_human=True)
    if not result.ok:  # FR-14: edits are re-validated
        await db.set_case(state["case_id"], escalation_reason="edit rejected: " + "; ".join(result.errors)[:900])
        return {"review_errors": result.errors}
    final = decision.model_dump(mode="json")
    await _remember_review(state, review_id, action, final["lines"])
    return {"decision": final, "decided_by": who, "review_errors": [], "route": "auto"}


async def _ask_customer(state, action) -> dict:
    """REV-ACTIONS / LOOP-LIMITS (policy v4.1): a reviewer may ask the customer for more information once per case."""
    rules = case_policy(state)
    if not is_v4(rules):
        return {"review_errors": ["asking the customer for information needs policy v4.1 or later"]}
    if state.get("info_requested"):
        return {"review_errors": ["the customer was already asked once for this case; decide on the evidence held"]}
    if not action.note.strip():
        return {"review_errors": ["write the question for the customer in the note"]}
    await db.set_case(state["case_id"], status="awaiting_customer", info_requested_at=datetime.now(UTC),
                      info_question=action.note[:1000])
    await db.audit(state["case_id"], "info_requested", {"reviewer": action.reviewer_id,
                                                         "reply_days": rules["loop_limits"]["reviewer_info_request"]["reply_days"]})
    return {"info_requested": True, "awaiting_info": True, "review_errors": [], "status": "awaiting_customer"}


async def await_customer(state):
    """Wait for the customer's reply, or for the reply period to end (scheduler), then go back to the reviewer.
    Without a reply the reviewer decides on the evidence already held."""
    payload = interrupt({"waiting_for": "customer_reply", "case_id": state["case_id"]})
    replied = (payload or {}).get("event") == "customer_reply"
    text = None
    if replied:
        text = mask((payload or {}).get("text", ""))[:2000]
        if injection.detect(text):
            text = injection.sanitize(text)       # screened like any customer text; nothing here reaches a model
    case = await db.get_case(state["case_id"]) or {}
    cf = {**(case.get("case_file") or {}), "customer_reply": text, "info_outcome": "reply" if replied else "no_reply"}
    await db.set_case(state["case_id"], status="awaiting_review", case_file=cf, info_reply=text)
    await db.audit(state["case_id"], "info_reply_received" if replied else "info_reply_timeout", {})
    return {"awaiting_info": False, "customer_reply": text, "status": "awaiting_review"}


async def _remember_review(state, review_id: str, action, human_lines: list[dict]) -> None:
    """Reviewer-correction memory: only accepted reviews, after validation. Read by people, never the AI."""
    await review_memory.record(
        feedback_id=review_id, case_id=state["case_id"], source="review", reviewer_id=action.reviewer_id,
        action=action.action, claim_reason=state["claim"]["reason"], policy=state.get("policy"),
        tier=state.get("tier"), ai_lines=(state.get("decision") or {}).get("lines"), human_lines=human_lines,
        note=action.note, versions=state.get("versions"))


# ---------------------------------------------------------------- 9. execute + finalize

MESSAGE_ATTEMPTS = 2


async def draft_customer_message(state, decision: Decision) -> tuple[dict, dict]:
    """Draft the outcome message and check it against the decision (CM rules in the validator).
    Falls back to the deterministic template if the AI is unavailable or fails the check twice,
    so a message always exists and never states more than was decided. Returns (message, updates)."""
    case_id = state["case_id"]
    ctx = customer_message.context(case_id, decision, customer_message.item_labels(state),
                                   (state.get("facts") or {}).get("sanitized_summary", ""))
    method = ctx["refund_method"]
    updates: dict = {"cost_usd": 0.0}
    errors: list[str] = []
    if not state.get("llm_unavailable"):
        for _ in range(MESSAGE_ATTEMPTS):
            res, u = await _llm(state, "customer_message", {**ctx, "validator_errors": errors} if errors else ctx,
                                CustomerMessage)
            updates["cost_usd"] += u.get("cost_usd", 0.0)
            if u.get("versions"):
                updates["versions"] = u["versions"]
            if res is None:
                break
            check = validate_customer_message(res.obj, decision, method=method)
            if check.ok:
                await db.audit(case_id, "customer_message_drafted", {"source": "ai", "retries": len(errors) > 0})
                return {**res.obj.model_dump(mode="json"), "source": "ai"}, updates
            errors = check.errors
    msg = customer_message.template_from_context(ctx)
    tmpl_check = validate_customer_message(msg, decision, method=method)  # built from the decision: should pass
    if not tmpl_check.ok:
        log.error("customer message template failed its own check for %s: %s", case_id, tmpl_check.errors)
    await db.audit(case_id, "customer_message_drafted", {"source": "template", "ai_errors": errors[:5]})
    return {**msg.model_dump(mode="json"), "source": "template"}, updates


async def executor(state):
    decision = Decision.model_validate(state["decision"])
    versions = state.get("versions", {})
    message, msg_updates = await draft_customer_message(state, decision)
    did = await commit_decision(
        case_id=state["case_id"], order_id=state["claim"]["order_id"], decision=decision,
        decided_by=state.get("decided_by", "system"), policy_version=case_policy(state)["policy_version"],
        prompt_version=versions.get("reasoner_prompt"), model_version=versions.get("reasoner_model"),
        received_lines=set(state.get("inspections", {})), customer_message=message,
        customer_id=state["claim"].get("customer_id"))
    try:  # future precedent; the scheduler embeds it. Never blocks execution.
        await precedents.save_profile(state)
    except Exception as exc:  # noqa: BLE001
        log.warning("precedent profile not saved for %s: %s", state["case_id"], exc)
    return {"decision_id": did, "status": "executing", **msg_updates}


async def finalize(state):
    """The relay resolves the case and releases the lock once its effects are applied."""
    await db.audit(state["case_id"], "graph_complete", {"decision_id": state.get("decision_id"),
                                                        "cost_usd": round(state.get("cost_usd", 0.0), 6)})
    await db.set_case(state["case_id"], cost_usd=round(state.get("cost_usd", 0.0), 6))
    return {}
