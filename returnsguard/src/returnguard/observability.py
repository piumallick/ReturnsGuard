"""OpenTelemetry tracing to Arize Phoenix (FR-20). Every attribute is PII-masked.
If the OTel SDK or an endpoint is missing, spans become no-ops; tracing never blocks a case."""

from __future__ import annotations

import os
from contextlib import contextmanager

from returnguard.guardrails.pii import mask

_tracer = None


def setup_tracing(service_name: str | None = None) -> None:
    global _tracer
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        return
    provider = TracerProvider(resource=Resource.create({"service.name": service_name or os.getenv(
        "OTEL_SERVICE_NAME", "returnguard")}))
    if endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        except ImportError:
            pass
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer("returnguard")


@contextmanager
def span(name: str, **attrs):
    if _tracer is None:
        yield None
        return
    with _tracer.start_as_current_span(name) as s:
        for k, v in attrs.items():
            if v is None:
                continue
            s.set_attribute(k, mask(v) if isinstance(v, str) else v)
        yield s
