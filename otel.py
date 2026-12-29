"""OpenTelemetry & W3C Trace Context instrumentation for GlassReef Control Plane.

Emits OTel GenAI semantic conventions (`gen_ai.*`) plus GlassReef governance attributes
(`reef.tenant_id`, `reef.sponsor_sub`, `reef.agent_profile`, `reef.card_id`, `reef.gate_decision`,
`reef.artifact_uri`) to any OTLP/HTTP collector (GCP Cloud Trace, Datadog, Grafana Tempo,
or an OTel Collector feeding the offline GLASSREEF Proof Engine).
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import secrets
from typing import Any, Iterator

try:
    from opentelemetry import trace as otel_trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    _HAS_OTEL = True
except Exception:  # pragma: no cover
    otel_trace = None  # type: ignore[assignment]
    OTLPSpanExporter = None  # type: ignore[assignment]
    Resource = None  # type: ignore[assignment]
    TracerProvider = None  # type: ignore[assignment]
    BatchSpanProcessor = None  # type: ignore[assignment]
    TraceContextTextMapPropagator = None  # type: ignore[assignment]
    _HAS_OTEL = False

try:
    from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter
    _HAS_GCP_TRACE = True
except Exception:  # pragma: no cover
    CloudTraceSpanExporter = None  # type: ignore[assignment]
    _HAS_GCP_TRACE = False

_FALLBACK_TRACE_CTX: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "reef_fallback_trace_ctx", default=None
)
_INCOMING_TRACEPARENT_CTX: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "reef_incoming_traceparent_ctx", default=None
)
_OTEL_INITIALIZED = False


def init_otel() -> dict[str, Any]:
    """Initialize OTel TracerProvider; attach OTLP or native GCP Cloud Trace exporter when enabled."""
    global _OTEL_INITIALIZED
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    gcp_trace_on = os.getenv("ENABLE_GCP_CLOUD_TRACE", "").strip().lower() in ("1", "true", "yes")
    service_name = os.getenv("OTEL_SERVICE_NAME", "glassreef-control-plane").strip()
    exporter_mode = "otlp" if endpoint else ("gcp_cloud_trace" if (gcp_trace_on and _HAS_GCP_TRACE) else "none")

    if not _HAS_OTEL or _OTEL_INITIALIZED:
        return {
            "enabled": bool(_HAS_OTEL and exporter_mode != "none"),
            "exporter": exporter_mode,
            "sdk_installed": _HAS_OTEL,
            "gcp_trace_installed": _HAS_GCP_TRACE,
            "endpoint_configured": bool(endpoint),
            "service_name": service_name,
        }

    resource = Resource.create({"service.name": service_name, "reef.component": "control-plane"})
    provider = TracerProvider(resource=resource)
    if endpoint:
        traces_endpoint = endpoint if endpoint.rstrip("/").endswith("/v1/traces") else f"{endpoint.rstrip('/')}/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_endpoint)))
    elif gcp_trace_on and _HAS_GCP_TRACE and CloudTraceSpanExporter is not None:
        provider.add_span_processor(BatchSpanProcessor(CloudTraceSpanExporter()))
    otel_trace.set_tracer_provider(provider)
    _OTEL_INITIALIZED = True
    return {
        "enabled": exporter_mode != "none",
        "exporter": exporter_mode,
        "sdk_installed": True,
        "gcp_trace_installed": _HAS_GCP_TRACE,
        "endpoint_configured": bool(endpoint),
        "service_name": service_name,
    }


def parse_traceparent(header_val: str | None) -> tuple[str, str] | None:
    """Parse W3C `traceparent: 00-<32-hex-trace-id>-<16-hex-span-id>-<flags>`."""
    if not header_val:
        return None
    parts = header_val.strip().split("-")
    if len(parts) < 4:
        return None
    trace_id, span_id = parts[1].lower(), parts[2].lower()
    if len(trace_id) == 32 and len(span_id) == 16:
        return trace_id, span_id
    return None


def bind_incoming_traceparent(header_val: str | None) -> tuple[str, str]:
    """Bind an incoming W3C `traceparent` (or mint a fresh trace/span pair) for the request."""
    parsed = parse_traceparent(header_val)
    if parsed:
        _FALLBACK_TRACE_CTX.set(parsed)
        _INCOMING_TRACEPARENT_CTX.set(f"00-{parsed[0]}-{parsed[1]}-01")
        return parsed
    _INCOMING_TRACEPARENT_CTX.set(None)
    fresh = (secrets.token_hex(16), secrets.token_hex(8))
    _FALLBACK_TRACE_CTX.set(fresh)
    return fresh


def current_trace_context() -> tuple[str, str]:
    """Return active `(trace_id, span_id)` from OTel span or request-bound W3C context."""
    if _HAS_OTEL and otel_trace is not None:
        span = otel_trace.get_current_span()
        ctx = span.get_span_context() if span else None
        if ctx and ctx.is_valid:
            return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"
    bound = _FALLBACK_TRACE_CTX.get()
    if bound:
        return bound
    fresh = (secrets.token_hex(16), secrets.token_hex(8))
    _FALLBACK_TRACE_CTX.set(fresh)
    return fresh


def format_traceparent(trace_id: str | None = None, span_id: str | None = None) -> str:
    tid, sid = (trace_id, span_id) if (trace_id and span_id) else current_trace_context()
    return f"00-{tid}-{sid}-01"


def inject_trace_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """Copy headers and attach W3C `traceparent` from the active OTel span or request context."""
    out: dict[str, str] = dict(headers or {})
    out.setdefault("traceparent", format_traceparent())
    return out


@contextlib.contextmanager
def start_reef_span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[Any]:
    """Open an OTel span with sanitized `reef.*` / `gen_ai.*` attributes (no-op safe)."""
    if _HAS_OTEL and otel_trace is not None:
        tracer = otel_trace.get_tracer("reef.control_plane")
        parent_ctx = None
        cur_span = otel_trace.get_current_span()
        cur_sc = cur_span.get_span_context() if cur_span else None
        if not (cur_sc and cur_sc.is_valid):
            incoming_tp = _INCOMING_TRACEPARENT_CTX.get()
            if incoming_tp and TraceContextTextMapPropagator is not None:
                parent_ctx = TraceContextTextMapPropagator().extract({"traceparent": incoming_tp})
        with tracer.start_as_current_span(name, context=parent_ctx) as span:
            for k, v in (attributes or {}).items():
                if v is not None:
                    span.set_attribute(k, v if isinstance(v, (bool, int, float, str)) else str(v))
            yield span
    else:
        yield None
