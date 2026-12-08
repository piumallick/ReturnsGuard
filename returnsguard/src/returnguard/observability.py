"""Tracing to LangSmith (FR-20), the only tracing backend.

On when LANGSMITH_TRACING=true and LANGSMITH_API_KEY is set; otherwise every helper is a no-op
and tracing never blocks a case. Traces go to LANGSMITH_PROJECT (default "returnguard").

PII: all trace data goes through one LangSmith client whose inputs, outputs and metadata are
PII-masked before they leave the process. span() opens a tracing context bound to that client,
so LangGraph's automatic node traces and the wrapped LLM clients (llm/providers.py) nested
inside it use the masked client too.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any

from returnguard.guardrails.pii import mask_obj

log = logging.getLogger("returnguard.tracing")

_client = None
_project = "returnguard"
_service = "returnguard"


def tracing_enabled() -> bool:
    return os.getenv("LANGSMITH_TRACING", "").lower() == "true" and bool(os.getenv("LANGSMITH_API_KEY"))


def _masked(data: dict) -> dict:
    return mask_obj(data or {})


def setup_tracing(service_name: str | None = None) -> None:
    """Create the masked LangSmith client once per process."""
    global _client, _project, _service
    _service = service_name or _service
    if not tracing_enabled():
        log.info("LangSmith tracing off (set LANGSMITH_TRACING=true and LANGSMITH_API_KEY to enable)")
        return
    try:
        from langsmith import Client
    except ImportError:
        log.warning("langsmith is not installed: tracing off")
        return
    _project = os.getenv("LANGSMITH_PROJECT", "returnguard")
    _client = Client(hide_inputs=_masked, hide_outputs=_masked, hide_metadata=_masked)
    log.info("LangSmith tracing on: project %s, service %s", _project, _service)


def get_client():
    """The masked LangSmith client, or None when tracing is off."""
    return _client


def wrap_llm_client(client: Any, kind: str) -> Any:
    """Wrap an OpenAI or Anthropic SDK client so each call is traced as an LLM run
    (model, tokens, latency). Returns the client unchanged when tracing is off."""
    if _client is None:
        return client
    try:
        from langsmith import wrappers
        return wrappers.wrap_openai(client) if kind == "openai" else wrappers.wrap_anthropic(client)
    except Exception as exc:  # noqa: BLE001  never let tracing break model calls
        log.warning("could not wrap %s client for tracing: %s", kind, exc)
        return client


class _Span:
    """Lets callers attach attributes to the current run (shown as LangSmith metadata)."""

    def __init__(self, run):
        self._run = run

    def set_attribute(self, key: str, value: Any) -> None:
        if self._run is not None:
            self._run.add_metadata({key: value})


@contextmanager
def span(name: str, run_type: str = "chain", **attrs):
    """A traced run named `name`. Runs started inside it, including LangGraph nodes and
    LLM calls, nest under it in LangSmith."""
    if _client is None:
        yield None
        return
    from langsmith import trace, tracing_context
    meta = {"service": _service, **{k: v for k, v in attrs.items() if v is not None}}
    with tracing_context(client=_client, project_name=_project, enabled=True), \
            trace(name, run_type=run_type, inputs=meta, metadata=meta, project_name=_project,
                  client=_client) as run:
        yield _Span(run)
