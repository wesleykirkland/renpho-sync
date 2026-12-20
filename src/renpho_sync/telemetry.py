"""OpenTelemetry for renpho-sync: traces, metrics and trace-stamped logs over OTLP.

The same shape as yourphr-sync's, configured by the standard variables:

  OTEL_SERVICE_NAME=renpho-sync
  OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
  OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318
  OTEL_TRACES_EXPORTER=otlp / OTEL_METRICS_EXPORTER=otlp   ("none" turns one off)
  OTEL_SDK_DISABLED=true                                    (everything off)

- **Traces**: a span per pass and per step, and a client span for every httpx call
  to Health Assistant. Spans carry counts and ids, never a measurement value.
  (Renpho's client uses `requests`, which is not instrumented: its calls show up as
  the `renpho fetch` step.)
- **Metrics**: every series of :class:`renpho_sync.metrics.Metrics`, read at each
  export. A counter ``renpho_sync_x_total`` is exported as ``renpho_sync_x``, which
  the gateway's prometheusremotewrite turns back into ``renpho_sync_x_total``.
- **Logs** stay on stdout (gelf to Loki); every line ends with ``trace_id=<hex>``
  while a span is active.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from renpho_sync import __version__
from renpho_sync.metrics import KINDS, Metrics

tracer = trace.get_tracer("renpho_sync", __version__)
log = logging.getLogger("renpho_sync")

_providers: list[Any] = []


def _enabled(signal: str) -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        return False
    if not (
        os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        or os.environ.get(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT")
    ):
        return False
    return os.environ.get(f"OTEL_{signal.upper()}_EXPORTER", "otlp").lower() != "none"


def setup(metrics: Metrics) -> None:
    """Start the providers the environment asks for. Safe to call without any."""
    from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource

    resource = Resource.create(
        {
            SERVICE_NAME: os.environ.get("OTEL_SERVICE_NAME", "renpho-sync"),
            SERVICE_VERSION: __version__,
        }
    )
    if _enabled("traces"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=resource)
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)
        HTTPXClientInstrumentor().instrument(tracer_provider=provider)
        _providers.append(provider)
    if _enabled("metrics"):
        from opentelemetry import metrics as otel_metrics
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        interval = int(os.environ.get("OTEL_METRIC_EXPORT_INTERVAL", "30000"))
        reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(), export_interval_millis=interval
        )
        provider = MeterProvider(resource=resource, metric_readers=[reader])
        otel_metrics.set_meter_provider(provider)
        register(provider.get_meter("renpho_sync", __version__), metrics)
        _providers.append(provider)
    if logging.getLogger().handlers:
        _stamp_logs()
    log.info(
        "telemetry: traces %s, metrics %s",
        "on" if _enabled("traces") else "off",
        "on" if _enabled("metrics") else "off",
    )


def register(meter: Any, metrics: Metrics) -> None:
    """One observable instrument per known series, read from ``metrics``."""
    from opentelemetry.metrics import CallbackOptions, Observation

    for name, (kind, text) in KINDS.items():

        def callback(_options: CallbackOptions, name: str = name) -> Iterator[Observation]:
            for labels, value in metrics.series(name):
                yield Observation(value, dict(labels))

        if kind == "counter":
            meter.create_observable_counter(
                name.removesuffix("_total"), callbacks=[callback], description=text
            )
        else:
            meter.create_observable_gauge(name, callbacks=[callback], description=text)


def shutdown() -> None:
    """Flush and stop (a `once` run exits right after its pass)."""
    for provider in _providers:
        try:
            provider.force_flush()
            provider.shutdown()
        except Exception:
            log.warning("telemetry: flush failed", exc_info=True)


class _TraceStamp(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        ctx = trace.get_current_span().get_span_context()
        record.trace = f" trace_id={ctx.trace_id:032x}" if ctx.is_valid else ""
        return True


def _stamp_logs() -> None:
    for handler in logging.getLogger().handlers:
        handler.addFilter(_TraceStamp())
        fmt = handler.formatter._fmt if handler.formatter else "%(message)s"
        if "%(trace)s" not in (fmt or ""):
            handler.setFormatter(logging.Formatter((fmt or "%(message)s") + "%(trace)s"))


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Span]:
    """A span that records an exception and marks itself failed when one escapes."""
    with tracer.start_as_current_span(
        name, attributes={k: v for k, v in attributes.items() if v is not None}
    ) as current:
        try:
            yield current
        except Exception as exc:
            current.record_exception(exc)
            current.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def fail(current: Span, reason: str) -> None:
    """Mark ``current`` failed without an exception."""
    current.set_status(Status(StatusCode.ERROR, reason))
