"""An OpenTelemetry collector of the tests' own: what arrives there is what left.

`collector` is one HTTP server for the run, and this process's tracing is set up once to
send to it as `app/main.py` sets it up (the redactor, exception text withheld), but each
span as it ends, so a test reads what it did. Metrics are sent to it by a test that does.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple

import pytest
from app.core import telemetry
from app.core.telemetry import configure_tracing
from app.core.tracing import steps_begin_no_trace
from app.shared.tracing import exported_attributes
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)


class Arrived(NamedTuple):
    """A span as the collector has it."""

    name: str
    trace_id: str
    span_id: str
    parent_id: str
    attributes: dict[str, Any]
    links: list[tuple[str, str]]
    failed: bool
    kind: int


def _value(value: Any) -> Any:
    return getattr(value, value.WhichOneof("value"))


def attributes_of(pairs: Any) -> dict[str, Any]:
    return {pair.key: _value(pair.value) for pair in pairs}


class Collector:
    """What was sent, as it came."""

    def __init__(self) -> None:
        self.bodies: list[tuple[str, dict[str, str], bytes]] = []
        self.url = ""

    def clear(self) -> None:
        self.bodies.clear()

    @property
    def everything(self) -> bytes:
        """Each request's headers and body, to look for what must not be there."""
        return b"\n".join(
            path.encode() + repr(headers).encode() + body
            for path, headers, body in self.bodies
        )

    @property
    def spans(self) -> list[Arrived]:
        found = []
        for path, _, body in self.bodies:
            if not path.endswith("/v1/traces"):
                continue
            sent = ExportTraceServiceRequest.FromString(body)
            for resource in sent.resource_spans:
                for scope in resource.scope_spans:
                    found += [
                        Arrived(
                            span.name,
                            span.trace_id.hex(),
                            span.span_id.hex(),
                            span.parent_span_id.hex(),
                            attributes_of(span.attributes),
                            [(k.trace_id.hex(), k.span_id.hex()) for k in span.links],
                            span.status.code == 2,
                            span.kind,
                        )
                        for span in scope.spans
                    ]
        return found

    def span(self, name: str) -> Arrived:
        """The one span of that name."""
        [found] = [span for span in self.spans if span.name == name]
        return found

    @property
    def metric_requests(self) -> list[ExportMetricsServiceRequest]:
        return [
            ExportMetricsServiceRequest.FromString(body)
            for path, _, body in self.bodies
            if path.endswith("/v1/metrics")
        ]


def _listening(collector: Collector) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            collector.bodies.append((self.path, dict(self.headers), body))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            """Quiet."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    collector.url = f"http://127.0.0.1:{server.server_address[1]}"
    return server


@pytest.fixture(scope="session")
def _collector() -> Iterator[Collector]:
    collector = Collector()
    server = _listening(collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    provider = configure_tracing(
        "luxswirl-server",
        version="test",
        redact=exported_attributes,
        exception_text="withhold",
        exporter=OTLPSpanExporter(endpoint=f"{collector.url}/v1/traces"),
    )
    assert provider is not None
    steps_begin_no_trace(telemetry, provider)
    yield collector
    server.shutdown()
    server.server_close()


@pytest.fixture
def collector(_collector: Collector) -> Collector:
    _collector.clear()
    return _collector
