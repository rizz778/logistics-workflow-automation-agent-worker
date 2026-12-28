"""Lightweight observability helpers for the Agent Worker.

Provides:
- OpenTelemetry tracing helpers (W3C traceparent extraction + safe span context manager)
- OTLP exporter setup (compatible with Arize Phoenix, Jaeger, Tempo, Grafana Cloud)
- Prometheus metrics (safe against module reloads in embedded Gateway mode)
- Structured JSON log formatter correlated with trace_id / span_id
"""
import json
import logging
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional

from config.settings import settings

# --- Optional OpenTelemetry imports (graceful no-op if not installed) ---
try:
    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.trace import Status, StatusCode
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
except ImportError:
    trace = None
    Resource = None
    TracerProvider = None
    BatchSpanProcessor = None
    OTLPSpanExporter = None
    Status = None
    StatusCode = None
    TraceContextTextMapPropagator = None

# --- Optional Prometheus imports (graceful no-op if not installed) ---
try:
    from prometheus_client import REGISTRY, Counter, Histogram
except ImportError:
    REGISTRY = None
    Counter = None
    Histogram = None

logger = logging.getLogger("agent_worker.observability")

_tracer = None


class _NoOpMetric:
    """Fallback metric object when prometheus_client is unavailable."""

    def labels(self, *args, **kwargs):
        return self

    def inc(self, amount: float = 1) -> None:
        pass

    def observe(self, amount: float) -> None:
        pass


def _get_or_create_counter(name: str, documentation: str, labelnames=()):
    if Counter is None or REGISTRY is None:
        return _NoOpMetric()
    existing = getattr(REGISTRY, "_names_to_collectors", {}).get(name)
    if existing is not None:
        return existing
    try:
        return Counter(name, documentation, labelnames)
    except ValueError:
        return getattr(REGISTRY, "_names_to_collectors", {}).get(name, _NoOpMetric())


def _get_or_create_histogram(name: str, documentation: str, labelnames=(), buckets=None):
    if Histogram is None or REGISTRY is None:
        return _NoOpMetric()
    existing = getattr(REGISTRY, "_names_to_collectors", {}).get(name)
    if existing is not None:
        return existing
    kwargs = {"labelnames": labelnames}
    if buckets is not None:
        kwargs["buckets"] = buckets
    try:
        return Histogram(name, documentation, **kwargs)
    except ValueError:
        return getattr(REGISTRY, "_names_to_collectors", {}).get(name, _NoOpMetric())


# --- Worker & Pipeline Prometheus Metrics ---
WORKER_TASKS_PROCESSED_TOTAL = _get_or_create_counter(
    "worker_tasks_processed_total",
    "Total shipment tasks processed by the agent worker",
    ["event_type", "outcome"],
)

WORKER_DLQ_TOTAL = _get_or_create_counter(
    "worker_dlq_total",
    "Total shipment tasks routed to the Dead Letter Queue",
)

WORKER_TASK_DURATION = _get_or_create_histogram(
    "worker_task_duration_seconds",
    "End-to-end worker processing duration in seconds",
    ["event_type"],
)

LLM_CALL_DURATION = _get_or_create_histogram(
    "llm_call_duration_seconds",
    "Duration of individual LLM calls in seconds",
    ["provider", "model", "stage"],
)

LLM_TOKENS_TOTAL = _get_or_create_counter(
    "llm_tokens_total",
    "Total LLM tokens consumed by provider, model, and type",
    ["provider", "model", "token_type"],
)

LLM_RETRIES_TOTAL = _get_or_create_counter(
    "llm_retries_total",
    "Total extraction/LLM retry attempts scheduled",
    ["stage"],
)

ROUTER_FALLBACK_TOTAL = _get_or_create_counter(
    "router_fallback_total",
    "Total times router fell back from LLM draft to deterministic template",
    ["reason"],
)

PIPELINE_DECISIONS_TOTAL = _get_or_create_counter(
    "pipeline_decisions_total",
    "Total compliance routing decisions made",
    ["decision"],
)

EXTRACTION_CONFIDENCE = _get_or_create_histogram(
    "extraction_confidence_score",
    "Distribution of average document extraction confidence scores",
    buckets=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 1.0),
)

HUMAN_REVIEW_ATTEMPTS = _get_or_create_histogram(
    "human_review_attempts",
    "Number of human review attempts recorded on re-validation",
    buckets=(0, 1, 2, 3, 4),
)

REVIEW_CAP_ESCALATIONS_TOTAL = _get_or_create_counter(
    "review_cap_escalations_total",
    "Total runs auto-escalated to amendment_required after exhausting review attempts",
)


# --- Tracing Helpers ---
def setup_worker_telemetry() -> None:
    """Initializes OTel tracing for standalone worker mode.

    If a TracerProvider is already registered (e.g. embedded inside Gateway),
    reuses it instead of overwriting the global provider.
    """
    global _tracer
    if not settings.otel_tracing_enabled or not trace:
        logger.debug("Worker OpenTelemetry tracing is disabled.")
        return

    try:
        current_provider = trace.get_tracer_provider()
        if isinstance(current_provider, TracerProvider):
            _tracer = trace.get_tracer(settings.otel_service_name)
            logger.info("Reusing existing OpenTelemetry TracerProvider for worker.")
            return

        resource = Resource.create({
            "service.name": settings.otel_service_name,
            "environment": settings.app_env,
        })
        provider = TracerProvider(resource=resource)

        exporter_kwargs: Dict[str, Any] = {}
        if settings.otel_exporter_otlp_endpoint:
            endpoint = settings.otel_exporter_otlp_endpoint.strip()
            exporter_kwargs["endpoint"] = endpoint
            exporter_kwargs["insecure"] = not endpoint.lower().startswith("https://")
        if settings.otel_exporter_otlp_headers:
            headers: Dict[str, str] = {}
            for pair in settings.otel_exporter_otlp_headers.split(","):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    if k.strip():
                        headers[k.strip()] = v.strip()
            if headers:
                exporter_kwargs["headers"] = headers

        processor = BatchSpanProcessor(OTLPSpanExporter(**exporter_kwargs))
        provider.add_span_processor(processor)

        trace.set_tracer_provider(provider)
        _tracer = trace.get_tracer(settings.otel_service_name)
        logger.info("Worker OpenTelemetry tracing initialized. Service: %s", settings.otel_service_name)
    except Exception as e:
        logger.warning("Failed to initialize worker OpenTelemetry (%s). Running without tracing.", e)


def get_worker_tracer():
    global _tracer
    if _tracer is not None:
        return _tracer
    if trace is not None:
        return trace.get_tracer(settings.otel_service_name)
    return None


def extract_trace_context(traceparent: Optional[str]):
    """Extracts a W3C TraceContext from a queue event's traceparent header."""
    if not traceparent or not TraceContextTextMapPropagator:
        return None
    try:
        return TraceContextTextMapPropagator().extract({"traceparent": traceparent})
    except Exception:
        return None


def set_span_attributes(span: Any, attributes: Optional[Dict[str, Any]]) -> None:
    if span is None or not attributes:
        return
    for key, val in attributes.items():
        if val is None:
            continue
        if isinstance(val, (bool, int, float, str)):
            span.set_attribute(key, val)
        else:
            span.set_attribute(key, str(val))


@contextmanager
def start_span(
    name: str,
    attributes: Optional[Dict[str, Any]] = None,
    context: Any = None,
) -> Iterator[Any]:
    """Safe OpenTelemetry span context manager (no-op when tracing is unavailable)."""
    tracer = get_worker_tracer()
    if tracer is None:
        yield None
        return

    with tracer.start_as_current_span(name, context=context) as span:
        set_span_attributes(span, attributes)
        try:
            yield span
        except Exception as exc:
            if span is not None and Status is not None and StatusCode is not None:
                try:
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                except Exception:
                    pass
            raise


# --- Structured JSON Logging ---
class WorkerJSONLogFormatter(logging.Formatter):
    """Formats worker logs as JSON with OpenTelemetry trace_id / span_id correlation."""

    def format(self, record: logging.LogRecord) -> str:
        log_data: Dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "service": settings.otel_service_name,
            "env": settings.app_env,
        }

        if trace is not None:
            try:
                current_span = trace.get_current_span()
                if current_span and current_span.get_span_context().is_valid:
                    span_ctx = current_span.get_span_context()
                    log_data["trace_id"] = format(span_ctx.trace_id, "032x")
                    log_data["span_id"] = format(span_ctx.span_id, "016x")
            except Exception:
                pass

        if hasattr(record, "shipment_id"):
            log_data["shipment_id"] = record.shipment_id

        if record.exc_info:
            log_data["exception"] = self.formatException(record.exc_info)

        return json.dumps(log_data)


def setup_worker_logging() -> None:
    """Configures structured JSON logging for the standalone worker process."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(WorkerJSONLogFormatter())

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers = [handler]
    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
