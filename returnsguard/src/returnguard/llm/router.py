"""Model routing (A11): task -> model class, primary -> backup failover, cost accounting.

- small model (GPT-6 Luna):   intake, injection, resample, resample_alt, customer_message
- frontier model (GPT-6 Luna by default, FRONTIER_MODEL_PRIMARY): reasoner, case_file, reviewer_qa
- backup provider (Claude):   same schemas, used on timeout / 5xx / invalid output
- both down:                  LLMUnavailable -> the graph degrades to human-only
- run_agent:                  a bounded tool-using loop (the abuse investigator), same failover chain
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ValidationError

from returnguard.config import Settings, get_settings
from returnguard.guardrails.pii import mask_obj
from returnguard.llm import cost as costs
from returnguard.llm.providers import AnthropicProvider, FakeProvider, OpenAIProvider, Provider, ToolCall, schema_for

PROMPT_DIR = Path(__file__).parent / "prompts"
TASK_CLASS = {"intake": "small", "injection": "small", "resample": "small", "resample_alt": "small",
              "reasoner": "frontier", "case_file": "frontier", "customer_message": "small",
              "reviewer_qa": "frontier", "investigator": "frontier",
              "judge": "frontier", "policy_qa": "frontier"}
# From policy v4 the case prompts know the new reason codes, fault, shipping and gifts. Cases on older policies
# keep the prompts they were evaluated with.
PROMPT_VERSION_V4 = {"reasoner": "reasoner_v4", "resample": "resample_v5", "resample_alt": "resample_alt_v4"}
PROMPT_VERSION = {"intake": "intake_v1", "injection": "injection_v1", "resample": "resample_v4",
                  "resample_alt": "resample_alt_v3", "reasoner": "reasoner_v3", "case_file": "case_file_v1",
                  "customer_message": "customer_message_v1", "reviewer_qa": "reviewer_qa_v1",
                  "investigator": "investigator_v2", "judge": "judge_v2",
                  "policy_qa": "policy_qa_v1"}

MAX_TOKENS = {"judge": 6000, "policy_qa": 3000}   # output budget per task (reasoning tokens count against it); default 1500


class LLMUnavailable(Exception):
    pass


class CaseFileOut(BaseModel):
    summary: str


@dataclass
class LLMResult:
    obj: BaseModel
    provider: str
    model: str
    prompt_version: str
    cost_usd: float
    latency_ms: int
    failover: bool


@lru_cache(maxsize=16)
def load_prompt(version: str) -> str:
    return (PROMPT_DIR / f"{version}.md").read_text(encoding="utf-8")


class LLMRouter:
    def __init__(self, settings: Settings | None = None):
        self.s = settings or get_settings()
        if self.s.llm_mode == "fake":
            fake = FakeProvider()
            self.chain = {"small": [(fake, "fake-small")], "frontier": [(fake, "fake-frontier")]}
        else:
            chain_small: list[tuple[Provider, str]] = []
            chain_frontier: list[tuple[Provider, str]] = []
            if self.s.openai_api_key:
                oa = OpenAIProvider(self.s.openai_api_key)
                chain_small.append((oa, self.s.small_model_primary))
                chain_frontier.append((oa, self.s.frontier_model_primary))
            if self.s.anthropic_api_key:
                an = AnthropicProvider(self.s.anthropic_api_key)
                chain_small.append((an, self.s.small_model_backup))
                chain_frontier.append((an, self.s.frontier_model_backup))
            if not chain_small:
                raise RuntimeError("LLM_MODE=live needs OPENAI_API_KEY and/or ANTHROPIC_API_KEY")
            self.chain = {"small": chain_small, "frontier": chain_frontier}

    def estimate(self, task: str, context: dict) -> float:
        model = self.chain[TASK_CLASS[task]][0][1]
        return costs.estimate(model, len(json.dumps(context)) + 3000)

    @staticmethod
    def prompt_version(task: str, context: dict) -> str:
        from returnguard.policy.loader import is_v4, load_policy
        pv = context.get("policy_version")
        if task in PROMPT_VERSION_V4 and pv and is_v4(load_policy(pv)):
            return PROMPT_VERSION_V4[task]
        return PROMPT_VERSION[task]

    async def run(self, task: str, context: dict, out_model: type[BaseModel]) -> LLMResult:
        version = self.prompt_version(task, context)
        system = load_prompt(version)
        safe_ctx = mask_obj(context)                     # PII never leaves the trusted zone
        user = json.dumps(safe_ctx, default=str)
        schema = schema_for(out_model)
        errors = []
        for i, (provider, model) in enumerate(self.chain[TASK_CLASS[task]]):
            t0 = time.perf_counter()
            try:
                raw = await asyncio.wait_for(
                    provider.complete(model=model, system=system, user=user, schema=schema,
                                      schema_name=out_model.__name__, context=safe_ctx, task=task,
                                      timeout=self.s.llm_timeout_seconds, max_tokens=MAX_TOKENS.get(task, 1500)),
                    timeout=self.s.llm_timeout_seconds + 2)
                obj = out_model.model_validate(raw.data)
                return LLMResult(obj=obj, provider=provider.name, model=model, prompt_version=version,
                                 cost_usd=costs.cost_usd(model, raw.input_tokens, raw.output_tokens),
                                 latency_ms=int((time.perf_counter() - t0) * 1000), failover=i > 0)
            except (TimeoutError, ValidationError, json.JSONDecodeError, Exception) as exc:  # noqa: BLE001
                errors.append(f"{provider.name}/{model}: {type(exc).__name__}: {str(exc)[:200]}")
        raise LLMUnavailable("; ".join(errors))

    async def run_agent(self, task: str, context: dict, tools: list[dict], call_tool, out_model: type[BaseModel],
                        *, max_turns: int, max_calls_per_turn: int, timeout: float) -> LLMResult:
        """A bounded tool-using loop. The model calls `tools` (run by `call_tool(name, args)`, results
        masked before the model sees them) and ends by calling `submit` with an `out_model`. The last
        turn is forced to submit. A provider that fails anywhere in the loop is replaced by the next
        one, which starts over (tool calls already made stay on record: they are real lookups)."""
        version = PROMPT_VERSION[task]
        system = load_prompt(version)
        safe_ctx = mask_obj(context)
        user = json.dumps(safe_ctx, default=str)
        all_tools = [*tools, {"name": "submit", "description": f"Submit your {out_model.__name__}. Call it once, "
                                                               "on its own, when you are done.",
                              "parameters": schema_for(out_model)}]
        errors = []
        for i, (provider, model) in enumerate(self.chain[TASK_CLASS[task]]):
            t0 = time.perf_counter()
            tokens = [0, 0]

            async def loop(provider=provider, model=model, tokens=tokens):
                state = provider.agent_start(system, user, safe_ctx)
                for turn in range(max_turns):
                    t = await provider.agent_turn(model=model, state=state, tools=all_tools,
                                                  force_submit=turn == max_turns - 1,
                                                  timeout=self.s.llm_timeout_seconds)
                    tokens[0] += t.input_tokens
                    tokens[1] += t.output_tokens
                    sub = next((c for c in t.calls if c.name == "submit"), None)
                    if sub is not None:
                        return out_model.model_validate(sub.args)
                    if not t.calls:
                        raise ValueError("turn ended without a tool call")
                    run = t.calls[:max_calls_per_turn]
                    outs = await asyncio.gather(*[call_tool(c.name, c.args) for c in run])
                    results: list[tuple[ToolCall, dict]] = [(c, mask_obj(o)) for c, o in zip(run, outs)]
                    results += [(c, {"error": f"over {max_calls_per_turn} calls in one turn: not run"})
                                for c in t.calls[max_calls_per_turn:]]
                    provider.agent_results(state, results)
                raise ValueError("no submit within the turn budget")

            try:
                obj = await asyncio.wait_for(loop(), timeout=timeout)
                return LLMResult(obj=obj, provider=provider.name, model=model, prompt_version=version,
                                 cost_usd=costs.cost_usd(model, tokens[0], tokens[1]),
                                 latency_ms=int((time.perf_counter() - t0) * 1000), failover=i > 0)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{provider.name}/{model}: {type(exc).__name__}: {str(exc)[:200]}")
        raise LLMUnavailable("; ".join(errors))


_router: LLMRouter | None = None


def get_router() -> LLMRouter:
    global _router
    if _router is None:
        _router = LLMRouter()
    return _router
