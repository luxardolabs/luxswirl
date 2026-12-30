"""The server's metrics as OpenTelemetry's, sent to a collector.

There is one set of figures, the Prometheus registry `/metrics` writes out
(`MetricsCollectorCoreService`), the agents' own among them, since each agent sends its
own with its heartbeats. This turns what the registry holds into OTLP as it is sent, under
the same names and labels, so nothing is counted twice and no agent needs a collector.

Read from the standard environment, as traces are: `OTEL_EXPORTER_OTLP_ENDPOINT` (or
`OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`), `OTEL_METRICS_EXPORTER=none` to send none, and
`OTEL_METRIC_EXPORT_INTERVAL` in milliseconds (60000).
"""

from __future__ import annotations

import asyncio
import math
import os
import threading
import time
from collections.abc import Callable, Sequence

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    Gauge,
    MetricsData,
    NumberDataPoint,
    ResourceMetrics,
    ScopeMetrics,
    Sum,
)
from opentelemetry.sdk.metrics.export import Metric as OtlpMetric
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from prometheus_client.metrics_core import Metric
from prometheus_client.samples import Sample

from app.shared.logger import get_logger
from app.shared.otlp import CollectorSession, quiet_exporters

logger = get_logger("luxswirl.telemetry.metrics")

_DEFAULT_INTERVAL_SECONDS = 60.0
_LEAST_INTERVAL_SECONDS = 1.0
# The most figures in one request: a collector refuses a body past its limit whole.
_POINTS_PER_REQUEST = 5000
# How long a pass waits for its sending: past it, it goes on alone and the next pass
# sends nothing until it is over.
_SEND_WITHIN_SECONDS = 30.0

# One series: its name and its labels.
type _Series = tuple[str, frozenset[tuple[str, str]]]


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def off_reason() -> str | None:
    """Why no metrics are sent, or None when they are; judged as the telemetry module
    judges it for traces."""
    if _env("OTEL_SDK_DISABLED").lower() == "true":
        return "OTEL_SDK_DISABLED=true"
    exporters = {
        name.strip().lower()
        for name in _env("OTEL_METRICS_EXPORTER").split(",")
        if name.strip()
    }
    if exporters and "otlp" not in exporters:
        return "OTEL_METRICS_EXPORTER names no otlp exporter"
    if not (
        _env("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")
        or _env("OTEL_EXPORTER_OTLP_ENDPOINT")
    ):
        return "no OTEL_EXPORTER_OTLP_ENDPOINT"
    protocol = _env("OTEL_EXPORTER_OTLP_METRICS_PROTOCOL") or _env(
        "OTEL_EXPORTER_OTLP_PROTOCOL"
    )
    if protocol and protocol.lower() != "http/protobuf":
        return "OTEL_EXPORTER_OTLP_PROTOCOL is not http/protobuf"
    return None


def export_interval() -> float:
    """The seconds from one export to the next."""
    try:
        seconds = float(_env("OTEL_METRIC_EXPORT_INTERVAL")) / 1000
    except ValueError:
        return _DEFAULT_INTERVAL_SECONDS
    if not math.isfinite(seconds) or seconds <= 0:
        return _DEFAULT_INTERVAL_SECONDS
    return max(seconds, _LEAST_INTERVAL_SECONDS)


class _Starts:
    """Since when each running total counts. It falls back when what counts it starts
    again (an agent's totals are its own, since its process started), and counts from
    then on."""

    def __init__(self, now: int) -> None:
        self._began = now
        self._last: dict[_Series, tuple[int, float]] = {}
        self._seen_at = now

    def of(self, series: _Series, value: float) -> int:
        """Since when `series`, now at `value`, counts."""
        start, last = self._last.get(series, (self._began, 0.0))
        if value < last:
            start = self._seen_at
        self._last[series] = (start, value)
        return start

    def keep(self, seen: set[_Series], now: int) -> None:
        """Forget every series but those `seen` in the pass at `now`."""
        self._last = {key: kept for key, kept in self._last.items() if key in seen}
        self._seen_at = now


class MetricsExport:
    """Sends the registry's figures to a collector."""

    def __init__(self, *, version: str, environment: str) -> None:
        quiet_exporters()
        self._exporter = OTLPMetricExporter(
            session=CollectorSession("metrics"),
            max_export_batch_size=_POINTS_PER_REQUEST,
        )
        attributes = {
            "service.version": version,
            "service.namespace": "luxswirl",
            "deployment.environment.name": environment,
        }
        resource = Resource.create(attributes)
        # What the SDK calls a service nobody named.
        if str(resource.attributes["service.name"]).startswith("unknown_service"):
            resource = resource.merge(Resource({"service.name": "luxswirl-server"}))
        self._resource = resource
        self._scope = InstrumentationScope("luxswirl.metrics", version)
        self._starts = _Starts(time.time_ns())
        self._sending: threading.Thread | None = None

    def metrics_data(
        self, families: Sequence[Metric], now: int, *, part: bool = False
    ) -> MetricsData:
        """`families` as OTLP metrics at `now` (Unix nanoseconds). They are all there
        are, or `part` of them: what is not among those is not gone."""
        seen: set[_Series] = set()
        metrics = [
            metric for family in families for metric in self._metrics(family, now, seen)
        ]
        if not part:
            self._starts.keep(seen, now)
        scope = ScopeMetrics(scope=self._scope, metrics=metrics, schema_url="")
        return MetricsData(
            resource_metrics=[
                ResourceMetrics(
                    resource=self._resource, scope_metrics=[scope], schema_url=""
                )
            ]
        )

    def _metrics(
        self, family: Metric, now: int, seen: set[_Series]
    ) -> list[OtlpMetric]:
        """One family's metrics, one for each name its samples have: a counter's total
        a running sum, anything else as it stands."""
        named: dict[str, list[Sample]] = {}
        for sample in family.samples:
            # When a counter was made, which its start says here.
            if not (family.type == "counter" and sample.name.endswith("_created")):
                named.setdefault(sample.name, []).append(sample)
        out = []
        for name, samples in named.items():
            data: Sum | Gauge
            if family.type == "counter":
                data = Sum(
                    data_points=[
                        self._point(sample, now, self._start(sample, seen))
                        for sample in samples
                    ],
                    aggregation_temporality=AggregationTemporality.CUMULATIVE,
                    is_monotonic=True,
                )
            else:
                data = Gauge(data_points=[self._point(each, now) for each in samples])
            out.append(OtlpMetric(name, family.documentation, "", data))
        return out

    def _start(self, sample: Sample, seen: set[_Series]) -> int:
        series = (sample.name, frozenset(sample.labels.items()))
        seen.add(series)
        return self._starts.of(series, sample.value)

    @staticmethod
    def _point(sample: Sample, now: int, start: int = 0) -> NumberDataPoint:
        return NumberDataPoint(
            attributes=dict(sample.labels),
            start_time_unix_nano=start,
            time_unix_nano=now,
            value=float(sample.value),
        )

    async def send(self, families: Sequence[Metric], *, part: bool = False) -> bool:
        """Send `families`, all there are or `part` of them; whether this pass sent them. Nothing waits on a collector:
        it is spoken to in a thread no stop waits for, one at a time."""
        if self._sending is not None and self._sending.is_alive():
            return False
        data = self.metrics_data(families, time.time_ns(), part=part)
        done = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._sending = threading.Thread(
            target=self._export,
            args=(data, lambda: loop.call_soon_threadsafe(done.set)),
            name="metrics-export",
            daemon=True,
        )
        self._sending.start()
        try:
            await asyncio.wait_for(done.wait(), _SEND_WITHIN_SECONDS)
            self._sending = None
        except TimeoutError:
            logger.debug("Metrics are still being sent")
        return True

    def _export(self, data: MetricsData, told: Callable[[], object]) -> None:
        """In the thread: send, and say so to the loop, if it still runs."""
        # swallowed-exceptions: `CollectorSession` says when nothing is taken; whatever
        # else breaks is logged here, and the next pass sends the figures as they are.
        try:
            self._exporter.export(data)
        except Exception:
            logger.exception("Metrics could not be sent")
        try:
            told()
        except RuntimeError:
            logger.debug("Metrics sent as the server stopped")
