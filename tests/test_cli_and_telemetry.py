"""The command line, the metrics server and the OpenTelemetry wiring."""

from __future__ import annotations

import io
import logging
import os
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from test_renpho_sync import PATIENT

from renpho_sync import __main__ as cli
from renpho_sync import telemetry
from renpho_sync.metrics import Metrics, serve

READY = {
    "HA_URL": "http://health-assistant-backend:8000",
    "RENPHO_SYNC_RENPHO_EMAIL": "reader@example.org",
    "RENPHO_SYNC_RENPHO_PASSWORD": "pw",
    "RENPHO_SYNC_HA_API_TOKEN": "ha_pat_test",
    "RENPHO_SYNC_HA_PATIENT_ID": PATIENT,
}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """A clean environment: nothing of renpho-sync's, OTel off, state in tmp."""
    for key in list(os.environ):
        if key.startswith(("RENPHO_SYNC_", "HA_", "OTEL_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("RENPHO_SYNC_STATE_DIR", str(tmp_path))
    return monkeypatch


def _set(mp: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for k, v in values.items():
        mp.setenv(k, v)


def test_once_runs_a_locked_pass_and_returns_its_result(env: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []
    result = [True]

    def fake(cfg: object, metrics: object, *, backfill: bool) -> bool:
        calls.append(backfill)
        return result[0]

    env.setattr(cli, "locked_pass", fake)
    assert cli.main(["once"]) == 2  # not configured
    _set(env, READY)
    assert cli.main(["once"]) == 0
    result[0] = False
    assert cli.main(["once", "--backfill"]) == 1
    assert calls == [False, True]


def test_serve_starts_metrics_and_runs_forever(env: pytest.MonkeyPatch) -> None:
    started: list[int] = []
    env.setattr(cli, "serve", lambda metrics, port: started.append(port))
    env.setattr(cli, "run_forever", lambda cfg, metrics: None)
    _set(env, READY)
    assert cli.main([]) == 0
    assert cli.main(["serve"]) == 0
    assert started == [9109, 9109]


def test_check_names_each_problem_or_says_ok(
    env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="renpho_sync")
    assert cli.main(["check"]) == 2
    assert sum("not configured" in r.getMessage() for r in caplog.records) == 5
    _set(env, READY)
    assert cli.main(["check"]) == 0
    assert any("configuration ok" in r.getMessage() for r in caplog.records)


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as done:
        cli.main(["--version"])
    assert done.value.code == 0
    assert capsys.readouterr().out.startswith("renpho-sync ")


# ---- metrics server --------------------------------------------------------------


def test_metrics_server_serves_metrics_and_health() -> None:
    metrics = Metrics()
    metrics.inc("renpho_sync_runs_total", result="ok")
    metrics.inc("renpho_sync_runs_total", result="error")
    metrics.set("renpho_sync_configured", 1)
    metrics.set("renpho_sync_unknown_series", 2, note='a "quoted"\\value\n')
    server = serve(metrics, 0)
    port = server.server_address[1]
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read()
        assert b'renpho_sync_runs_total{result="ok"} 1' in body
        assert b"renpho_sync_configured 1" in body
        assert body.count(b"# TYPE renpho_sync_runs_total counter") == 1
        assert b"# TYPE renpho_sync_unknown_series untyped" in body
        assert b'note="a \\"quoted\\"\\\\value\\n"' in body
        health = urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5)
        assert health.status == 200
        assert health.read() == b"ok\n"
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=5)
        assert caught.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


# ---- telemetry -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "traces", "metrics"),
    [
        ({}, False, False),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_SDK_DISABLED": "true"},
            False,
            False,
        ),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"}, True, True),
        ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c:4318/v1/traces"}, True, False),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_METRICS_EXPORTER": "none"},
            True,
            False,
        ),
    ],
)
def test_signals_are_on_only_when_configured(
    env: pytest.MonkeyPatch, values: dict[str, str], traces: bool, metrics: bool
) -> None:
    env.delenv("OTEL_SDK_DISABLED")
    _set(env, values)
    assert telemetry._enabled("traces") is traces
    assert telemetry._enabled("metrics") is metrics


def test_setup_starts_both_providers_and_shutdown_flushes_them(
    env: pytest.MonkeyPatch,
) -> None:
    from opentelemetry import metrics as otel_metrics
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http import metric_exporter, trace_exporter
    from opentelemetry.instrumentation import httpx as httpx_instrumentation
    from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    installed: dict[str, object] = {}
    env.delenv("OTEL_SDK_DISABLED")
    _set(env, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9", "OTEL_SERVICE_NAME": "t"})
    # Nothing global changes and nothing leaves the process.
    env.setattr(trace_exporter, "OTLPSpanExporter", InMemorySpanExporter)
    env.setattr(
        metric_exporter, "OTLPMetricExporter", lambda: ConsoleMetricExporter(out=io.StringIO())
    )
    env.setattr(trace, "set_tracer_provider", lambda p: installed.setdefault("traces", p))
    env.setattr(otel_metrics, "set_meter_provider", lambda p: installed.setdefault("metrics", p))

    class NoInstrumentation:
        def instrument(self, **kw: object) -> None:
            installed["httpx"] = kw

    env.setattr(httpx_instrumentation, "HTTPXClientInstrumentor", NoInstrumentation)
    env.setattr(telemetry, "_providers", [])
    metrics = Metrics()
    metrics.inc("renpho_sync_runs_total", result="ok")
    metrics.set("renpho_sync_configured", 1)
    telemetry.setup(metrics)
    assert set(installed) == {"traces", "metrics", "httpx"}
    assert len(telemetry._providers) == 2
    telemetry.shutdown()


def test_each_series_is_one_observable_instrument_read_at_collection() -> None:
    made: dict[str, tuple[str, object]] = {}

    class Meter:
        def create_observable_counter(self, name: str, callbacks: list, description: str):
            made[name] = ("counter", callbacks[0])

        def create_observable_gauge(self, name: str, callbacks: list, description: str):
            made[name] = ("gauge", callbacks[0])

    metrics = Metrics()
    metrics.inc("renpho_sync_runs_total", result="ok")
    metrics.set("renpho_sync_configured", 1)
    telemetry.register(Meter(), metrics)
    kind, callback = made["renpho_sync_runs"]  # counters lose _total (see the docstring)
    assert kind == "counter"
    [observation] = list(callback(None))  # type: ignore[operator]
    assert (observation.value, dict(observation.attributes)) == (1, {"result": "ok"})
    kind, callback = made["renpho_sync_configured"]
    assert kind == "gauge"
    assert [o.value for o in callback(None)] == [1]  # type: ignore[operator]


def test_setup_without_log_handlers_does_not_stamp(env: pytest.MonkeyPatch) -> None:
    root = logging.getLogger()
    env.setattr(root, "handlers", [])
    env.setattr(telemetry, "_providers", [])
    telemetry.setup(Metrics())
    assert root.handlers == []


def test_a_failed_flush_is_logged_not_raised(
    env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        def force_flush(self) -> None:
            raise RuntimeError("collector gone")

    env.setattr(telemetry, "_providers", [Broken()])
    caplog.set_level(logging.WARNING, logger="renpho_sync")
    telemetry.shutdown()
    assert any("flush failed" in r.getMessage() for r in caplog.records)


def test_stamping_logs_twice_does_not_stamp_twice() -> None:
    handler = logging.StreamHandler(io.StringIO())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        telemetry._stamp_logs()
        telemetry._stamp_logs()
        fmt = handler.formatter._fmt  # type: ignore[union-attr]
        assert fmt is not None
        assert fmt.count("%(trace)s") == 1
    finally:
        root.removeHandler(handler)


def test_stamped_lines_carry_the_trace_inside_a_span() -> None:
    from opentelemetry.sdk.trace import TracerProvider

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    tracer = TracerProvider().get_tracer("t")
    try:
        telemetry._stamp_logs()
        logging.getLogger("renpho_sync.test").warning("outside")
        with tracer.start_as_current_span("s"):
            logging.getLogger("renpho_sync.test").warning("inside")
    finally:
        root.removeHandler(handler)
    outside, inside = stream.getvalue().splitlines()
    assert outside == "outside"
    assert inside.startswith("inside trace_id=")


def test_a_span_records_an_escaping_exception_and_fail_marks_one() -> None:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import StatusCode

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    original = telemetry.tracer
    telemetry.tracer = provider.get_tracer("t")
    try:
        with pytest.raises(ValueError), telemetry.span("boom", skipped=None, kept=1):
            raise ValueError("x")
        with telemetry.span("quiet") as current:
            telemetry.fail(current, "no reason")
    finally:
        telemetry.tracer = original
    boom, quiet = exporter.get_finished_spans()
    assert boom.status.status_code is StatusCode.ERROR
    assert dict(boom.attributes or {}) == {"kept": 1}
    assert boom.events[0].name == "exception"
    assert quiet.status.status_code is StatusCode.ERROR
