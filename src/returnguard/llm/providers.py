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
from returnguard.policy.engine import damaged_disposition


@dataclass
class RawResult:
    data: dict
    input_tokens: int
    output_tokens: int


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Turn:
    """One model turn in a tool-using loop: the tools it asked for, and what the turn cost."""
    calls: list[ToolCall]
    input_tokens: int
    output_tokens: int


class Provider(Protocol):
    name: str

    async def complete(self, *, model: str, system: str, user: str, schema: dict, schema_name: str,
                       context: dict, task: str, timeout: float, max_tokens: int = 1500) -> RawResult: ...

    # Tool-using loop (llm.router.LLMRouter.run_agent drives it). `state` is the provider's own
    # conversation record; tools are {"name", "description", "parameters"} with JSON-schema parameters.
    def agent_start(self, system: str, user: str, context: dict) -> dict: ...

    async def agent_turn(self, *, model: str, state: dict, tools: list[dict], force_submit: bool,
                         timeout: float) -> Turn: ...

    def agent_results(self, state: dict, results: list[tuple[ToolCall, dict]]) -> None: ...


class OpenAIProvider:
    name = "openai"

    def __init__(self, api_key: str):
        from openai import AsyncOpenAI  # lazy

        from returnguard.observability import wrap_llm_client
        self.client = wrap_llm_client(AsyncOpenAI(api_key=api_key, max_retries=1), "openai")

    async def complete(self, *, model, system, user, schema, schema_name, context, task, timeout, max_tokens=1500):
        resp = await self.client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": {"name": schema_name, "schema": schema}},
            max_completion_tokens=max_tokens,
            timeout=timeout,
        )
        if resp.choices[0].finish_reason == "length":   # reasoning used the budget: say so, not "{}"
            raise ValueError(f"output cut off at {max_tokens} tokens")
        text = resp.choices[0].message.content or "{}"
        return RawResult(json.loads(text), resp.usage.prompt_tokens, resp.usage.completion_tokens)

    # The tool loop uses the Responses API: GPT-6 models refuse function tools with reasoning on in Chat
    # Completions. Reasoning items are passed back each turn so the model keeps its chain of thought.
    def agent_start(self, system, user, context):
        return {"instructions": system, "input": [{"role": "user", "content": user}]}

    async def agent_turn(self, *, model, state, tools, force_submit, timeout):
        resp = await self.client.responses.create(
            model=model, instructions=state["instructions"], input=state["input"], max_output_tokens=4000,
            timeout=timeout, tools=[{"type": "function", "strict": False, **t} for t in tools],
            tool_choice={"type": "function", "name": "submit"} if force_submit else "required")
        state["input"] += [item.model_dump(exclude_none=True) for item in resp.output]
        calls = [ToolCall(it.call_id, it.name, json.loads(it.arguments or "{}"))
                 for it in resp.output if getattr(it, "type", "") == "function_call"]
        return Turn(calls, resp.usage.input_tokens, resp.usage.output_tokens)

    def agent_results(self, state, results):
        state["input"] += [{"type": "function_call_output", "call_id": call.id, "output": json.dumps(res, default=str)}
                           for call, res in results]


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str):
        from anthropic import AsyncAnthropic  # lazy

        from returnguard.observability import wrap_llm_client
        self.client = wrap_llm_client(AsyncAnthropic(api_key=api_key, max_retries=1), "anthropic")

    async def complete(self, *, model, system, user, schema, schema_name, context, task, timeout, max_tokens=1500):
        resp = await self.client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            tools=[{"name": "submit", "description": f"Return the {schema_name}", "input_schema": schema}],
            tool_choice={"type": "tool", "name": "submit"},
            timeout=timeout,
        )
        block = next(b for b in resp.content if getattr(b, "type", "") == "tool_use")
        return RawResult(dict(block.input), resp.usage.input_tokens, resp.usage.output_tokens)

    def agent_start(self, system, user, context):
        return {"system": system, "messages": [{"role": "user", "content": user}]}

    async def agent_turn(self, *, model, state, tools, force_submit, timeout):
        resp = await self.client.messages.create(
            model=model, max_tokens=1500, system=state["system"], messages=state["messages"], timeout=timeout,
            tools=[{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                   for t in tools],
            tool_choice={"type": "tool", "name": "submit"} if force_submit else {"type": "any"})
        state["messages"].append({"role": "assistant", "content": resp.content})
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if getattr(b, "type", "") == "tool_use"]
        return Turn(calls, resp.usage.input_tokens, resp.usage.output_tokens)

    def agent_results(self, state, results):
        state["messages"].append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call.id, "content": json.dumps(res, default=str)}
            for call, res in results]})


class FakeProvider:
    """Deterministic rules standing in for models, so the plumbing can be exercised offline."""
    name = "fake"

    async def complete(self, *, model, system, user, schema, schema_name, context, task, timeout, max_tokens=1500):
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
        damaged_disp = damaged_disposition(line.get("category") or "")
        if cond == "damaged":
            return {**base, "resolution": "full_refund", "refund_amount": mx, "disposition": damaged_disp,
                    "rationale": "Inspection confirms damage."}
        if line.get("required_resolution") == "partial_refund" or (reason == "damaged" and cond is not None):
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


    @staticmethod
    def _policy_qa(ctx: dict) -> dict:
        """Offline stand-in: quote the first sentence of the top section and cite it."""
        secs = ctx.get("sections") or []
        if not secs:
            return {"covered": False, "answer": "No section given.", "citations": []}
        first = secs[0]["text"].split(". ")[0].strip()
        return {"covered": True, "answer": f"{first}. ({secs[0]['id']})", "citations": [secs[0]["id"]]}

    @staticmethod
    def _judge(ctx: dict) -> dict:
        """Offline stand-in for the explanation judge: flags dollar amounts that appear nowhere in the facts.
        Plumbing only; it says nothing about explanation quality."""
        import re
        facts = json.dumps(ctx["facts"])
        known = {round(float(x), 2) for x in re.findall(r"\d+(?:\.\d+)?", facts)}

        def grade(text: str) -> dict:
            bad = [m for m in re.findall(r"\$(\d+(?:\.\d{1,2})?)", text) if round(float(m), 2) not in known]
            issues = [{"quote": f"${m}", "kind": "wrong_amount", "problem": "amount not in the facts"} for m in bad]
            return {"faithfulness": 2 if bad else 5, "consistency": 5, "completeness": 4, "clarity": 4,
                    "critical_error": bool(bad), "issues": issues[:6]}
        return {name: grade(ctx["texts"].get(name, "")) for name in ("summary", "rationale")}

    # ---------------------------------------------------------------- abuse investigator (rules stand-in)
    # Fixed steps and fixed rules, so offline runs and tests exercise the loop. It doubles as the rules
    # baseline the live investigator is compared with; it is not a model.

    def agent_start(self, system, user, context):
        return {"context": context, "turn": 0, "results": []}

    async def agent_turn(self, *, model, state, tools, force_submit, timeout):
        state["turn"] += 1
        n, ctx = state["turn"], state["context"]
        if n == 1 and not force_submit:
            return Turn([ToolCall("f1", "prior_claims", {"reason": None, "limit": 20})], 400, 30)
        prior = next((r for c, r in state["results"] if c.name == "prior_claims"), {"claims": []})
        inr_orders = [c["order_id"] for c in prior.get("claims", [])
                      if any(ln.get("reason_code") == "not_received" for ln in c.get("lines", []))][:4]
        if n == 2 and inr_orders and not force_submit:
            return Turn([ToolCall(f"f2-{i}", "delivery_record", {"order_id": o}) for i, o in enumerate(inr_orders)],
                        600, 40)
        return Turn([ToolCall("fs", "submit", self._investigate(ctx, state["results"]))], 800, 120)

    def agent_results(self, state, results):
        state["results"].extend(results)

    @staticmethod
    def _investigate(ctx: dict, results: list) -> dict:
        prior = next((r for c, r in results if c.name == "prior_claims"), {"claims": [], "call_id": "context"})
        deliveries = [r for c, r in results if c.name == "delivery_record" and r.get("carrier_proof_of_delivery")]
        contradicted = sum(ln.get("inspection_contradicts_claim", False)
                           for c in prior.get("claims", []) for ln in c.get("lines", []))
        prof = ctx.get("customer_profile") or {}
        tags = any("reattached" in (ln.get("inspection_notes") or "").lower() for ln in ctx.get("lines", []))
        ev, pattern = [], "none"
        if deliveries:
            pattern = "false_not_received"
            ev.append({"fact": f"{len(deliveries)} earlier not-received claim(s) on orders the carrier shows "
                               "delivered with proof", "source": deliveries[0]["call_id"]})
        if tags:
            pattern = "wardrobing" if pattern == "none" else pattern
            ev.append({"fact": "warehouse found wear with tags reattached on this return", "source": "context"})
        if contradicted >= 2:
            pattern = "wardrobing" if pattern == "none" else pattern
            ev.append({"fact": f"{contradicted} earlier lines where the inspection contradicted the claim",
                       "source": prior.get("call_id", "context")})
        if prof.get("claims_before", 0) >= 4 and (prof.get("claims_per_order") or 0) >= 0.5:
            pattern = "serial_returning" if pattern == "none" else pattern
            ev.append({"fact": f"{prof['claims_before']} earlier claims, {prof['claims_per_order']} per order",
                       "source": "context"})
        strong = bool(ev)
        return {"abuse_signal": "strong" if strong else "none", "pattern": pattern, "evidence": ev,
                "recommend_escalation": strong,
                "summary": ("; ".join(e["fact"] for e in ev) if ev else "No abuse pattern in the history.")}


def schema_for(model: type[BaseModel]) -> dict:
    return model.model_json_schema()
