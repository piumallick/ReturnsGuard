"""Abuse investigator: a bounded, tool-using agent that looks for return abuse before an automatic payout.

Where it runs: after the confidence gate, only on cases about to be paid automatically, and only when
a cheap trigger fires (see `triggers`). Cases already going to a person are left alone.

What it may do: call read-only tools about the customer's EARLIER claims and deliveries, for a few
turns, then submit a verdict (models.InvestigationOut).

What it may not do: approve, deny or change an amount. Code reads one thing from the verdict:
whether the case goes to a person instead of being paid now. The decision itself is untouched, and
a reviewer still decides on the evidence (only a person may deny on judgement, R-08).

Checks on the verdict (`verdict`):
- every evidence item must cite "context" or a tool call that really happened; others are dropped;
- an escalation needs a non-"none" signal and at least one evidence item that survived that check.

If the agent fails (provider down, timeout, bad output), the case continues as it would have without
the investigator, and the failure is audited. The investigator is an extra check on cases that already
passed every guardrail; failing closed would turn its outage into a flood of escalations.

The customer's free-text note is never shown to the investigator (it is untrusted input), and no
tool returns notes. Facts come from the store, the carrier and the warehouse.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

from returnguard.models import AbuseSignal, InvestigationOut

MAX_TURNS = 4            # model turns, the last one forced to submit
MAX_CALLS_PER_TURN = 6
TRIGGER_RISK = 0.3       # below the 0.7 that already forces a person (R-06)
WEAR = ("used", "worn")
TAG_TELLS = ("reattached", "re-attached")

TOOLS = [
    {"name": "prior_claims",
     "description": "The customer's claims made BEFORE this one, newest first, with what the warehouse found "
                    "for each line (condition, notes) and whether the inspection contradicted the claim. "
                    "Customer notes are not included.",
     "parameters": {"type": "object", "properties": {
         "reason": {"type": ["string", "null"],
                    "enum": ["damaged", "wrong_item", "not_as_described", "late_return", "not_received",
                             "final_sale_dispute", None],
                    "description": "Only claims with a line for this reason. Null for all."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
         "required": ["reason", "limit"], "additionalProperties": False}},
    {"name": "delivery_record",
     "description": "Carrier delivery record for one of this customer's orders: delivered_at and whether "
                    "the carrier has proof of delivery. Use it on earlier not-received claims.",
     "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"], "additionalProperties": False}},
]


class Source(Protocol):
    """Where tool data comes from: the live store API, or the dataset in the offline eval."""
    async def profile(self, customer_id: str, before: str) -> dict | None: ...
    async def prior_claims(self, customer_id: str, before: str, limit: int, reason: str | None) -> list[dict]: ...
    async def delivery(self, customer_id: str, order_id: str) -> dict | None: ...


class ApiSource:
    def __init__(self, client):
        self.c = client

    async def profile(self, customer_id, before):
        return await self.c.get_customer_profile(customer_id, before)

    async def prior_claims(self, customer_id, before, limit, reason):
        return ((await self.c.get_prior_claims(customer_id, before, limit, reason)) or {}).get("claims", [])

    async def delivery(self, customer_id, order_id):
        return await self.c.get_delivery(customer_id, order_id)


class DatasetSource:
    """Offline: the same answers the mock store gives, straight from the dataset."""
    def __init__(self, history):
        self.h = history

    @staticmethod
    def _t(before: str) -> datetime:
        return datetime.fromisoformat(before.replace("Z", "+00:00"))

    async def profile(self, customer_id, before):
        return self.h.profile(customer_id, self._t(before))

    async def prior_claims(self, customer_id, before, limit, reason):
        return self.h.prior_claims(customer_id, self._t(before), limit, reason)

    async def delivery(self, customer_id, order_id):
        return self.h.delivery_record(customer_id, order_id)


def contradicts(reason: str | None, condition: str | None) -> bool:
    """The warehouse's finding contradicts the claim: claimed damaged but arrived undamaged, or claimed
    not as described but came back worn. Not proof of abuse on its own: honest mistakes happen."""
    if not condition:
        return False
    if reason == "damaged":
        return condition != "damaged"
    if reason == "not_as_described":
        return condition in WEAR
    return False


def current_lines(policy: dict, inspections: dict) -> list[dict]:
    out = []
    for ln in policy.get("lines", []):
        insp = inspections.get(ln["return_line_id"]) or {}
        out.append({"return_line_id": ln["return_line_id"], "reason_code": ln.get("reason_code"),
                    "category": ln.get("category"), "inspected_condition": ln.get("condition"),
                    "inspection_notes": insp.get("notes") or None,
                    "inspection_contradicts_claim": contradicts(ln.get("reason_code"), ln.get("condition"))})
    return out


def triggers(*, refund: float, claim_reason: str, risk_score: float | None, profile: dict | None,
             lines: list[dict]) -> list[str]:
    """Cheap, deterministic reasons to investigate. Empty: pay as decided, no AI call."""
    if refund <= 0:
        return []
    out = []
    if profile and profile.get("claims_before", 0) >= 1:
        out.append(f"{profile['claims_before']} earlier claim(s)")
    if any(ln["inspection_contradicts_claim"] for ln in lines):
        out.append("the inspection contradicts the claim")
    if any(t in (ln.get("inspection_notes") or "").lower() for ln in lines for t in TAG_TELLS):
        out.append("inspection notes mention reattached tags")
    if claim_reason == "not_received":
        out.append("not-received claim")
    if risk_score is not None and risk_score >= TRIGGER_RISK:
        out.append(f"risk {risk_score:.2f}")
    return out


def context(*, case_id: str, claim: dict, order: dict, decision: dict, lines: list[dict], profile: dict | None,
            risk_score: float | None, risk_reasons: list[str], trigger_reasons: list[str]) -> dict:
    return {"case_id": case_id, "claim_reason": claim["reason"], "requested_at": claim.get("requested_at"),
            "order_id": claim["order_id"], "order_delivered": bool(order.get("delivered_at")),
            "order_proof_of_delivery": bool(order.get("carrier_proof_of_delivery")),
            "refund_about_to_be_paid": round(sum(float(ln.get("refund_amount", 0)) for ln in decision["lines"]), 2),
            "lines": lines, "customer_profile": profile,
            "risk": {"score": risk_score, "reasons": risk_reasons}, "why_investigated": trigger_reasons,
            "budget": {"max_turns": MAX_TURNS, "max_calls_per_turn": MAX_CALLS_PER_TURN}}


@dataclass
class ToolBox:
    """Runs the agent's tool calls against a Source, numbers them T1, T2, ... and keeps them for the audit
    trail and the citation check."""
    source: Source
    customer_id: str
    before: str
    calls: list[dict] = field(default_factory=list)

    async def call(self, name: str, args: dict) -> dict:
        rec = {"call_id": f"T{len(self.calls) + 1}", "tool": name, "args": args, "result": None}
        self.calls.append(rec)  # reserve the id first, so calls run together still get distinct ids
        try:
            rec["result"] = await self._run(name, args or {})
        except Exception as exc:  # noqa: BLE001  a tool error is an answer, not a crash
            rec["result"] = {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        return {"call_id": rec["call_id"], **rec["result"]}

    async def _run(self, name: str, args: dict) -> dict:
        if name == "prior_claims":
            limit = max(1, min(int(args.get("limit") or 10), 20))
            claims = await self.source.prior_claims(self.customer_id, self.before, limit, args.get("reason"))
            for c in claims:
                for ln in c.get("lines", []):
                    ln["inspection_contradicts_claim"] = contradicts(ln.get("reason_code"),
                                                                     ln.get("inspected_condition"))
            return {"claims": claims, "count": len(claims)}
        if name == "delivery_record":
            rec = await self.source.delivery(self.customer_id, str(args.get("order_id", "")))
            return rec if rec is not None else {"error": "no such order for this customer"}
        return {"error": f"unknown tool {name}"}


def verdict(out: InvestigationOut, calls: list[dict]) -> dict:
    """Apply the checks and say what code will do. The only effect is `escalate`."""
    known = {"context"} | {c["call_id"] for c in calls}
    kept = [e.model_dump() for e in out.evidence if e.source in known]
    dropped = len(out.evidence) - len(kept)
    escalate = bool(out.recommend_escalation and out.abuse_signal != AbuseSignal.none and kept)
    return {"status": "done", "escalate": escalate, "abuse_signal": out.abuse_signal.value,
            "pattern": out.pattern.value, "summary": out.summary, "evidence": kept,
            "uncited_evidence_dropped": dropped, "tool_calls": len(calls)}


def before_time(claim: dict) -> str:
    v = claim.get("requested_at")
    if isinstance(v, datetime):
        return v.isoformat()
    return v or datetime.now(timezone.utc).isoformat()


def audit_calls(calls: list[dict]) -> list[dict]:
    """Tool calls for the audit row: names, arguments and result sizes, not the data itself."""
    return [{"call_id": c["call_id"], "tool": c["tool"], "args": c["args"],
             "result_bytes": len(json.dumps(c["result"], default=str))} for c in calls]
