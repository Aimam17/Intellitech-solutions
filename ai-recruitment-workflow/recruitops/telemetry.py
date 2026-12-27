"""Metrics (Prometheus) and traces (OpenTelemetry, e.g. to Langfuse or an OTel collector).

Redaction by design: metrics and spans carry agent names, job types, route templates, outcomes, token counts and
costs. They never carry candidate names, emails, document text, prompts or model output, so nothing personal
leaves the platform through telemetry. API spans are named by route template (``/tenants/{tenant_id}/…``), never
by the raw URL, which can hold search terms.

Both are optional: without ``prometheus-client`` or the OpenTelemetry SDK installed (``pip install .[observability]``)
the functions here do nothing.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterator

log = logging.getLogger("recruitops.telemetry")

try:
    from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest

    REGISTRY = CollectorRegistry()
    JOBS = Counter("recruitops_jobs_total", "Jobs finished, by agent, type and outcome", ["agent", "type", "outcome"],
                   registry=REGISTRY)
    JOB_SECONDS = Histogram("recruitops_job_seconds", "Job run time", ["agent"], registry=REGISTRY,
                            buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120))
    LLM_TOKENS = Counter("recruitops_llm_tokens_total", "Model tokens", ["agent", "purpose", "direction"], registry=REGISTRY)
    LLM_COST = Counter("recruitops_llm_cost_usd_total", "Model cost (USD, from configured prices)", ["agent", "purpose"],
                       registry=REGISTRY)
    QUEUE = Gauge("recruitops_queue_jobs", "Jobs by agent and status", ["agent", "status"], registry=REGISTRY)
    APPROVALS = Gauge("recruitops_approvals_pending", "Items waiting for a person", registry=REGISTRY)
    HTTP = Histogram("recruitops_http_seconds", "API latency by route template", ["method", "route", "status"],
                     registry=REGISTRY, buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))
except ImportError:  # pragma: no cover - optional dependency
    REGISTRY = None

_tracer = None


def setup_tracing(settings) -> None:
    """Export spans over OTLP/HTTP when ``otel_exporter_endpoint`` is set (Langfuse: .../api/public/otel)."""
    global _tracer
    if not settings.otel_exporter_endpoint or _tracer is not None:
        return
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        log.warning("otel_exporter_endpoint is set but the OpenTelemetry SDK is not installed (pip install .[observability])")
        return
    headers = dict(h.split("=", 1) for h in (settings.otel_exporter_headers or "").split(",") if "=" in h)
    provider = TracerProvider(resource=Resource.create({"service.name": settings.service_name,
                                                        "deployment.environment": settings.environment}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
        endpoint=settings.otel_exporter_endpoint.rstrip("/") + "/v1/traces", headers=headers)))
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer("recruitops")


@contextlib.contextmanager
def span(name: str, **attributes) -> Iterator[object | None]:
    if _tracer is None:
        yield None
        return
    with _tracer.start_as_current_span(name, attributes={k: v for k, v in attributes.items() if v is not None}) as s:
        yield s


def job_finished(agent: str, job_type: str, outcome: str, seconds: float) -> None:
    if REGISTRY is not None:
        JOBS.labels(agent, job_type, outcome).inc()
        JOB_SECONDS.labels(agent).observe(seconds)


def llm_used(agent: str, purpose: str, model: str, input_tokens: int, output_tokens: int, cost: float) -> None:
    """Counts and a GenAI span (Langfuse shows it as a generation with tokens and cost). No prompt or output."""
    if REGISTRY is not None:
        LLM_TOKENS.labels(agent, purpose, "input").inc(input_tokens)
        LLM_TOKENS.labels(agent, purpose, "output").inc(output_tokens)
        LLM_COST.labels(agent, purpose).inc(cost)
    with span(f"llm.{purpose}", **{"gen_ai.operation.name": "chat", "gen_ai.system": "anthropic",
                                    "gen_ai.request.model": model, "gen_ai.usage.input_tokens": input_tokens,
                                    "gen_ai.usage.output_tokens": output_tokens, "recruitops.agent": agent,
                                    "recruitops.cost_usd": cost}):
        pass


def http_observed(method: str, route: str, status: int, seconds: float) -> None:
    if REGISTRY is not None:
        HTTP.labels(method, route, str(status)).observe(seconds)


def refresh_gauges(session) -> None:
    """Queue depth per agent and pending approvals, read at scrape time."""
    if REGISTRY is None:
        return
    from sqlalchemy import func, select

    from recruitops.models import Approval, ApprovalStatus, Job

    QUEUE.clear()
    for agent, status, n in session.execute(select(Job.bot, Job.status, func.count()).group_by(Job.bot, Job.status)):
        QUEUE.labels(agent, getattr(status, "value", status)).set(n)
    APPROVALS.set(session.scalar(select(func.count(Approval.id)).where(Approval.status == ApprovalStatus.pending)) or 0)


def render() -> tuple[bytes, str]:
    if REGISTRY is None:
        return b"", "text/plain"
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


class Timer:
    def __init__(self):
        self.start = time.perf_counter()

    @property
    def seconds(self) -> float:
        return time.perf_counter() - self.start
