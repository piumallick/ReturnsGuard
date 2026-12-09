"""Model routing (A11): task -> model class, primary -> backup failover, cost accounting.

- small model (GPT-6 Luna):   intake, injection, resample, resample_alt, customer_message
- frontier model (GPT-6 Luna by default, FRONTIER_MODEL_PRIMARY): reasoner, case_file, reviewer_qa
- backup provider (Claude):   same schemas, used on timeout / 5xx / invalid output
- both down:                  LLMUnavailable -> the graph degrades to human-only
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
from returnguard.llm.providers import AnthropicProvider, FakeProvider, OpenAIProvider, Provider, schema_for

PROMPT_DIR = Path(__file__).parent / "prompts"
TASK_CLASS = {"intake": "small", "injection": "small", "resample": "small", "resample_alt": "small",
              "reasoner": "frontier", "case_file": "frontier", "customer_message": "small",
              "reviewer_qa": "frontier"}
PROMPT_VERSION = {"intake": "intake_v1", "injection": "injection_v1", "resample": "resample_v2",
                  "resample_alt": "resample_alt_v1", "reasoner": "reasoner_v1", "case_file": "case_file_v1",
                  "customer_message": "customer_message_v1", "reviewer_qa": "reviewer_qa_v1"}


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

    async def run(self, task: str, context: dict, out_model: type[BaseModel]) -> LLMResult:
        version = PROMPT_VERSION[task]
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
                                      timeout=self.s.llm_timeout_seconds),
                    timeout=self.s.llm_timeout_seconds + 2)
                obj = out_model.model_validate(raw.data)
                return LLMResult(obj=obj, provider=provider.name, model=model, prompt_version=version,
                                 cost_usd=costs.cost_usd(model, raw.input_tokens, raw.output_tokens),
                                 latency_ms=int((time.perf_counter() - t0) * 1000), failover=i > 0)
            except (asyncio.TimeoutError, ValidationError, json.JSONDecodeError, Exception) as exc:  # noqa: BLE001
                errors.append(f"{provider.name}/{model}: {type(exc).__name__}: {str(exc)[:200]}")
        raise LLMUnavailable("; ".join(errors))


_router: LLMRouter | None = None


def get_router() -> LLMRouter:
    global _router
    if _router is None:
        _router = LLMRouter()
    return _router
