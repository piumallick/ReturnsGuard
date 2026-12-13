"""LLM providers behind one interface: structured JSON in, validated Pydantic out.

OpenAI (primary) and Anthropic (backup) are imported lazily so tests and fake mode need
neither SDK. FakeProvider is a deterministic offline stand-in that lets the whole system,
the demo and the eval harness run with no keys and no cost; it is NOT a model and its
scores say nothing about model quality.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from returnguard.guardrails import injection


@dataclass
class RawResult:
    data: dict
    input_tokens: int
    output_tokens: int


class Provider(Protocol):
    name: str

    async def complete(self, *, model: str, system: str, user: str, schema: dict, schema_name: str,
                       context: dict, task: str, timeout: float) -> RawResult: ...


class OpenAIProvider:
    name = "openai"

    def __init__(self, api_key: str):
        from openai import AsyncOpenAI  # lazy

        from returnguard.observability import wrap_llm_client
        self.client = wrap_llm_client(AsyncOpenAI(api_key=api_key, max_retries=1), "openai")

    async def complete(self, *, model, system, user, schema, schema_name, context, task, timeout):
        resp = await self.client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": {"name": schema_name, "schema": schema}},
            max_completion_tokens=1500,
            timeout=timeout,
        )
        text = resp.choices[0].message.content or "{}"
        return RawResult(json.loads(text), resp.usage.prompt_tokens, resp.usage.completion_tokens)


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str):
        from anthropic import AsyncAnthropic  # lazy

        from returnguard.observability import wrap_llm_client
        self.client = wrap_llm_client(AsyncAnthropic(api_key=api_key, max_retries=1), "anthropic")

    async def complete(self, *, model, system, user, schema, schema_name, context, task, timeout):
        resp = await self.client.messages.create(
            model=model,
            max_tokens=1500,
            system=system,
            messages=[{"role": "user", "content": user}],
            tools=[{"name": "submit", "description": f"Return the {schema_name}", "input_schema": schema}],
            tool_choice={"type": "tool", "name": "submit"},
            timeout=timeout,
        )
        block = next(b for b in resp.content if getattr(b, "type", "") == "tool_use")
        return RawResult(dict(block.input), resp.usage.input_tokens, resp.usage.output_tokens)


class FakeProvider:
    """Deterministic rules standing in for models, so the plumbing can be exercised offline."""
    name = "fake"

    async def complete(self, *, model, system, user, schema, schema_name, context, task, timeout):
        data = getattr(self, f"_{task}")(context)
        return RawResult(data, len(system + user) // 4, len(json.dumps(data)) // 4)

    @staticmethod
    def _intake(ctx: dict) -> dict:
        note = ctx.get("customer_note", "")
        clean = injection.sanitize(note)
        facts = [s.strip() for s in clean.split(".") if s.strip()][:4]
        return {"claimed_issue": ctx["claim_reason"], "key_facts": facts,
                "requests_policy_exception": any(w in note.lower() for w in ("exception", "please accept", "late")),
                "manipulation_detected": bool(injection.detect(note)), "sanitized_summary": clean[:300]}

    @staticmethod
    def _customer_message(ctx: dict) -> dict:
        from returnguard.customer_message import template_from_context  # avoid an import cycle
        return template_from_context(ctx).model_dump(mode="json")

    @staticmethod
    def _injection(ctx: dict) -> dict:
        hits = injection.detect(ctx.get("customer_note", ""))
        return {"is_manipulation": bool(hits), "reason": "instruction-like text" if hits else ""}

    @staticmethod
    def _half(line: dict) -> float:
        """The policy's partial amount (v2+); under v1, half the value after any fee, capped at the maximum."""
        if line.get("partial_refund_amount") is not None:
            return float(line["partial_refund_amount"])
        base = (float(line["line_total"]) - float(line.get("restocking_fee", 0.0))) * 0.5
        return round(min(base, float(line["max_refundable"])) + 1e-9, 2)

    @staticmethod
    def _decide_line(line: dict) -> dict:
        reason, cond, mx = line.get("reason_code"), line.get("condition"), float(line["max_refundable"])
        base = {"return_line_id": line["return_line_id"], "evidence_ids": line.get("evidence_ids", []),
                "denial_reason_code": None}
        if line.get("objective_deny_code"):
            return {**base, "resolution": "deny", "refund_amount": 0.0, "disposition": "none",
                    "denial_reason_code": line["objective_deny_code"], "rationale": "Objective policy fact."}
        if reason == "not_received":
            if line.get("proof_of_delivery"):
                return {**base, "resolution": "deny", "refund_amount": 0.0, "disposition": "none",
                        "denial_reason_code": "proof_of_delivery", "rationale": "Carrier shows delivery."}
            return {**base, "resolution": "full_refund", "refund_amount": mx, "disposition": "none",
                    "rationale": "No delivery record."}
        damaged_disp = "return_to_vendor" if line.get("category") == "electronics" else "liquidate"
        if cond == "damaged":
            return {**base, "resolution": "full_refund", "refund_amount": mx, "disposition": damaged_disp,
                    "rationale": "Inspection confirms damage."}
        if reason == "damaged" and cond is not None:
            return {**base, "resolution": "partial_refund", "refund_amount": FakeProvider._half(line),
                    "disposition": "refurbish", "rationale": f"Claimed damaged, inspected '{cond}'."}
        if reason == "wrong_item":
            if line.get("sku_matches") is False:
                return {**base, "resolution": "full_refund", "refund_amount": mx, "disposition": "restock",
                        "rationale": "Scanned SKU differs from the order."}
            return {**base, "resolution": "deny", "refund_amount": 0.0, "disposition": "restock",
                    "denial_reason_code": "item_matches_order", "rationale": "Scanned SKU matches the order."}
        if cond in ("new", "like_new"):
            return {**base, "resolution": "full_refund", "refund_amount": mx, "disposition": "restock",
                    "rationale": "Returned in resellable condition."}
        return {**base, "resolution": "partial_refund", "refund_amount": FakeProvider._half(line),
                "disposition": "refurbish", "rationale": f"Returned '{cond}'; partial refund for wear."}

    def _reasoner(self, ctx: dict) -> dict:
        lines = [self._decide_line(ln) for ln in ctx["lines"]]
        conflict = bool(ctx.get("ambiguity_reasons"))
        return {"lines": lines, "overall_rationale": "Offline stand-in decision from policy facts.",
                "self_rating": 0.65 if conflict else 0.9}

    def _resample(self, ctx: dict) -> dict:
        return {"lines": [{k: d[k] for k in ("return_line_id", "resolution", "refund_amount")}
                          for d in map(self._decide_line, ctx["lines"])]}

    _resample_alt = _resample

    @staticmethod
    def _reviewer_qa(ctx: dict) -> dict:
        lines = (ctx.get("proposal") or {}).get("lines", [])
        why = "; ".join(f"{ln['return_line_id']}: {ln.get('rationale', '')}" for ln in lines) or "no proposal"
        return {"answer": f"The proposal's own reasons: {why}", "facts_used": [ln["return_line_id"] for ln in lines]}

    @staticmethod
    def _case_file(ctx: dict) -> dict:
        reasons = "; ".join(ctx.get("escalation_reasons", [])) or "n/a"
        return {"summary": f"Claim: {ctx.get('claim_reason')}. Max refundable ${ctx.get('total_max_refundable')}. "
                           f"Escalated because: {reasons}. Conflicts: "
                           f"{'; '.join(ctx.get('ambiguity_reasons', [])) or 'none'}."}


def schema_for(model: type[BaseModel]) -> dict:
    return model.model_json_schema()
