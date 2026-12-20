"""renpho-sync's metric store: counts and timestamps, never a measurement value.

Exported over OTLP by :mod:`renpho_sync.telemetry` (same shape as phr-sync's).
``/metrics`` (Prometheus text) stays on the health port for a quick `curl` while
debugging; nothing scrapes it.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KINDS = {
    "renpho_sync_configured": ("gauge", "1 when every required setting is present."),
    "renpho_sync_runs_total": ("counter", "Sync passes, by result."),
    "renpho_sync_last_run_timestamp_seconds": ("gauge", "When the last pass finished."),
    "renpho_sync_last_success_timestamp_seconds": (
        "gauge",
        "When the last pass without errors finished.",
    ),
    "renpho_sync_last_run_duration_seconds": ("gauge", "How long the last pass took."),
    "renpho_sync_days": ("gauge", "Weigh-in days Renpho returned on the last pass."),
    "renpho_sync_last_weigh_in_timestamp_seconds": (
        "gauge",
        "When the newest weigh-in Renpho returned was taken.",
    ),
    "renpho_sync_readings_written_total": (
        "counter",
        "Readings written to Health Assistant, by metric and action (created/updated).",
    ),
    "renpho_sync_duplicate_readings": (
        "gauge",
        "Days with more than one renpho-sync reading of a metric (left alone), by metric.",
    ),
    "renpho_sync_catalog_added_total": (
        "counter",
        "Biomarker definitions renpho-sync added to Health Assistant's catalog.",
    ),
    "renpho_sync_metric_unmapped": (
        "gauge",
        "1 while a Renpho metric has no biomarker definition in Health Assistant (not synced).",
    ),
    "renpho_sync_token_expiry_timestamp_seconds": (
        "gauge",
        "When the reader account's Renpho session expires (renewed by logging in again).",
    ),
    "renpho_sync_failures_total": ("counter", "Failed steps, by stage."),
}


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}

    def set(self, name: str, value: float, **labels: str) -> None:
        with self._lock:
            self._values[(name, tuple(sorted(labels.items())))] = value

    def inc(self, name: str, amount: float = 1, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._values[key] = self._values.get(key, 0) + amount

    def get(self, name: str, **labels: str) -> float:
        with self._lock:
            return self._values.get((name, tuple(sorted(labels.items()))), 0)

    def series(self, name: str) -> list[tuple[tuple[tuple[str, str], ...], float]]:
        """Every (labels, value) of one metric."""
        with self._lock:
            return [(labels, v) for (n, labels), v in self._values.items() if n == name]

    def render(self) -> str:
        with self._lock:
            items = sorted(self._values.items())
        lines: list[str] = []
        seen: set[str] = set()
        for (name, labels), value in items:
            if name not in seen:
                kind, text = KINDS.get(name, ("untyped", name))
                lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
                seen.add(name)
            label_text = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
            lines.append(f"{name}{{{label_text}}} {value:g}" if labels else f"{name} {value:g}")
        return "\n".join(lines) + "\n"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def serve(metrics: Metrics, port: int) -> ThreadingHTTPServer:
    """Serve /metrics and /healthz on ``port`` in a daemon thread."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/metrics":
                body = metrics.render().encode()
                content_type = "text/plain; version=0.0.4; charset=utf-8"
            elif self.path == "/healthz":
                body, content_type = b"ok\n", "text/plain; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass  # one line per healthcheck is noise in Loki

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="metrics").start()
    return server
