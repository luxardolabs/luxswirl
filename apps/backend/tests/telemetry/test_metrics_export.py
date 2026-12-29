"""Every figure /metrics has goes to a collector too, as /metrics has it."""

from __future__ import annotations

import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from app.background.metrics_export_worker import export_metrics
from app.core.otlp_metrics import MetricsExport, export_interval, off_reason
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    agent_checks_executed_total,
    agent_container_processes,
    agent_cpu_percent,
    agent_errors_total,
    agent_open_file_descriptors,
    check_latency_seconds,
)
from fixtures.collector import Collector, attributes_of
from prometheus_client import CollectorRegistry, Histogram
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy.ext.asyncio import AsyncSession

# One figure: its name, its labels, its value.
type Figures = dict[tuple[str, frozenset[tuple[str, str]]], float]
_LABELS = {"agent": "edge-01", "check": "é ✓", "type": "http", "target": "https://a:1"}


@pytest.fixture
def export(collector: Collector, monkeypatch: pytest.MonkeyPatch) -> MetricsExport:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    return MetricsExport(version="test", environment="testing")


def _points(collector: Collector) -> list[tuple[str, str, Any]]:
    return [
        (metric.name, metric.WhichOneof("data"), point)
        for request in collector.metric_requests
        for resource in request.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in getattr(metric, metric.WhichOneof("data")).data_points
    ]


def _arrived(collector: Collector) -> Figures:
    return {
        (name, frozenset(attributes_of(point.attributes).items())): point.as_double
        for name, _, point in _points(collector)
    }


def _on_metrics_page() -> Figures:
    text = MetricsCollectorCoreService.generate().decode()
    return {
        (sample.name, frozenset(sample.labels.items())): float(sample.value)
        for family in text_string_to_metric_families(text)
        for sample in family.samples
        if not sample.name.endswith("_created")
    }


@pytest.mark.integration
async def test_what_arrives_is_what_the_metrics_page_shows(
    db: AsyncSession, collector: Collector, export: MetricsExport
) -> None:
    check_latency_seconds.labels(**_LABELS).set(0.25)
    agent_checks_executed_total.set("edge-01", 12)
    agent_cpu_percent.labels(agent="edge-01").set(3.5)
    agent_errors_total.labels(agent="edge-01").inc(2)
    agent_container_processes.labels(agent="edge-01").set(37)
    agent_open_file_descriptors.labels(agent="edge-01").set(61)

    @asynccontextmanager
    async def session() -> AsyncIterator[AsyncSession]:
        yield db

    assert await export_metrics(export, session)
    arrived, shown = _arrived(collector), _on_metrics_page()
    assert arrived == shown
    # Each family of the page, those with no series yet left out.
    assert ("luxswirl_check_latency_seconds", frozenset(_LABELS.items())) in arrived
    executed = (
        "luxswirl_agent_checks_executed_total",
        frozenset({("agent", "edge-01")}),
    )
    assert arrived[executed] == 12
    of_the_agent = frozenset({("agent", "edge-01")})
    assert arrived["luxswirl_agent_container_processes", of_the_agent] == 37
    assert arrived["luxswirl_agent_open_file_descriptors", of_the_agent] == 61


@pytest.mark.unit
@pytest.mark.parametrize(
    ("named", "service"), [("", "luxswirl-server"), ("mine", "mine")]
)
async def test_whose_figures_they_are(
    collector: Collector, monkeypatch: pytest.MonkeyPatch, named: str, service: str
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    if named:
        monkeypatch.setenv("OTEL_SERVICE_NAME", named)
    export = MetricsExport(version="9.9", environment="testing")
    await export.send(MetricsCollectorCoreService.families())
    [request] = collector.metric_requests
    said = attributes_of(request.resource_metrics[0].resource.attributes)
    assert said["service.name"] == service
    assert said["service.version"] == "9.9"


@pytest.mark.unit
async def test_a_counter_is_a_running_sum_and_a_gauge_is_not(
    collector: Collector, export: MetricsExport
) -> None:
    agent_errors_total.labels(agent="edge-01").inc()
    await export.send(MetricsCollectorCoreService.families())
    kinds = {name: kind for name, kind, _ in _points(collector)}
    assert kinds["luxswirl_agent_errors_total"] == "sum"
    assert kinds["luxswirl_total_checks"] == "gauge"
    # A gauge whose name says total is a gauge there as on the page.
    assert "luxswirl_agent_errors_created" not in kinds


@pytest.mark.unit
async def test_a_total_that_falls_back_counts_from_then(
    collector: Collector, export: MetricsExport
) -> None:
    """The agent restarted: its totals are its own, since its process started."""

    async def start_of(total: int) -> int:
        collector.clear()
        agent_checks_executed_total.set("edge-02", total)
        await export.send(MetricsCollectorCoreService.families())
        [point] = [
            point
            for name, _, point in _points(collector)
            if name == "luxswirl_agent_checks_executed_total"
            and attributes_of(point.attributes) == {"agent": "edge-02"}
        ]
        assert point.start_time_unix_nano <= point.time_unix_nano
        return int(point.start_time_unix_nano)

    first = await start_of(100)
    assert await start_of(140) == first
    again = await start_of(3)
    assert again > first
    assert await start_of(9) == again
    agent_checks_executed_total.remove("edge-02")


@pytest.mark.unit
async def test_a_family_of_another_kind_is_sent_as_its_samples(
    collector: Collector, export: MetricsExport
) -> None:
    registry = CollectorRegistry()
    Histogram("later", "One a release adds", registry=registry).observe(3)
    await export.send(list(registry.collect()))
    assert {"later_bucket", "later_sum", "later_count"} <= {
        name for name, _, _ in _points(collector)
    }


@pytest.mark.unit
async def test_a_figure_that_is_no_number_costs_no_other(
    collector: Collector, export: MetricsExport
) -> None:
    check_latency_seconds.labels(**_LABELS).set(math.nan)
    await export.send(MetricsCollectorCoreService.families())
    assert len(_arrived(collector)) > 5
    check_latency_seconds.remove(*_LABELS.values())


@pytest.mark.unit
async def test_five_thousand_figures_a_request(
    collector: Collector, export: MetricsExport
) -> None:
    # The registry is the process's: what other tests set is sent with these.
    for i in range(12000):
        agent_cpu_percent.labels(agent=f"other{i}").set(i)
    for i in range(6000):
        check_latency_seconds.labels(**{**_LABELS, "check": f"c{i}"}).set(i)
    began = time.perf_counter()
    await export.send(MetricsCollectorCoreService.families())
    assert time.perf_counter() - began < 10
    assert len(collector.metric_requests) == math.ceil(len(_points(collector)) / 5000)
    assert sum(
        "luxswirl_check_latency" in name for name, _, _ in _points(collector)
    ) >= (6000)
    for i in range(6000):
        check_latency_seconds.remove(*{**_LABELS, "check": f"c{i}"}.values())
    for i in range(12000):
        agent_cpu_percent.remove(f"other{i}")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("environment", "off"),
    [
        ({}, True),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"}, False),
        ({"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://c:4318/v1/metrics"}, False),
        ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c:4318/v1/traces"}, True),
        (
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318",
                "OTEL_METRICS_EXPORTER": "none",
            },
            True,
        ),
        (
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318",
                "OTEL_SDK_DISABLED": "true",
            },
            True,
        ),
        (
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4317",
                "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
            },
            True,
        ),
    ],
)
def test_when_metrics_are_sent(
    environment: dict[str, str], off: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OTEL_METRICS_EXPORTER", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    assert (off_reason() is not None) is off


@pytest.mark.unit
@pytest.mark.parametrize(
    ("said", "seconds"),
    [("", 60), ("15000", 15), ("nonsense", 60), ("-1", 60), ("nan", 60), ("1", 1)],
)
def test_how_often(said: str, seconds: float, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", said)
    assert export_interval() == seconds
