"""LangSmith tracing: off by default, and anything sent is PII-masked."""

from returnguard import observability as obs


def test_tracing_off_without_flag_or_key(monkeypatch):
    monkeypatch.delenv("LANGSMITH_TRACING", raising=False)
    monkeypatch.setenv("LANGSMITH_API_KEY", "x")
    assert not obs.tracing_enabled()
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    assert not obs.tracing_enabled()


def test_span_and_wrap_are_noops_when_off(monkeypatch):
    monkeypatch.setattr(obs, "_client", None)
    with obs.span("case.process", case_id="RC00001") as sp:
        assert sp is None
    sentinel = object()
    assert obs.wrap_llm_client(sentinel, "openai") is sentinel


def test_trace_payloads_are_masked():
    out = obs._masked({"note": "email me at jane.doe@example.com", "nested": {"phone": "+1 415 555 0100"}})
    text = str(out)
    assert "jane.doe@example.com" not in text
    assert "555 0100" not in text
