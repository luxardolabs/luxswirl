"""
In-memory Prometheus metrics collector.

This service maintains metrics in memory and updates them as check results arrive,
rather than querying the database on every Prometheus scrape.

Performance:
- Memory footprint: ~70KB for 1000 checks
- Response time: <1ms (vs 2.5s database query)
- No database load on Prometheus scrapes
"""

import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest
from prometheus_client.core import CounterMetricFamily
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.latency_limits import over_limit
from app.core.liveness import agent_live, seen_live
from app.core.target_origin import target_origin
from app.core.telemetry import spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD, SeriesName
from app.crud.check_result_crud import CheckResultCRUD
from app.db import connected_within
from app.models.enum_model import ANSWER_CHECK_TYPES, CheckType
from app.models.heartbeat_model import HEARTBEAT_TARGET
from app.services.core._pool_series import PoolSeries
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.shared.logger import get_logger

# Server start time (set when this module is imported during lifespan startup).
# Used for the luxswirl_server_uptime_seconds metric.
_startup_monotonic = time.monotonic()

if TYPE_CHECKING:
    from app.models.agent_metric_model import AgentMetric
    from app.models.agent_model import Agent
    from app.models.check_model import Check
    from app.models.check_result_model import CheckResult

logger = get_logger("luxswirl.services.metrics_collector")

# Global registry for all LuxSwirl metrics
registry = CollectorRegistry()

# The connection pool's figures are read from the pool itself, so they can be told while
# it is full and nothing else can be brought up to date: a registry of their own holds
# them alone, and the global one has them with the rest.
pool_registry = CollectorRegistry()
_pool_series = PoolSeries()
pool_registry.register(_pool_series)
registry.register(_pool_series)

# How long a scrape or an export waits for a connection before it tells the pool's
# figures alone. Prometheus gives a scrape 10 seconds, less than the pool's own timeout.
CONNECT_WITHIN_SECONDS = 5.0

# ============================================================================
# CHECK METRICS
# ============================================================================

check_success = Gauge(
    "luxswirl_check_success",
    "Whether the check was successful (1 for success, 0 for failure)",
    ["agent", "check", "type", "target"],
    registry=registry,
)

check_up = Gauge(
    "luxswirl_check_up",
    "Whether the check is still reporting (1) or has stopped (0)",
    ["agent", "check", "type", "target"],
    registry=registry,
)

check_latency_seconds = Gauge(
    "luxswirl_check_latency_seconds",
    "The check latency in seconds",
    ["agent", "check", "type", "target"],
    registry=registry,
)

heartbeat_run_seconds = Gauge(
    "luxswirl_heartbeat_run_seconds",
    "How long the last run of a heartbeat's job took, for a job that says when it "
    "starts",
    ["agent", "check", "type", "target"],
    registry=registry,
)

check_degraded = Gauge(
    "luxswirl_check_degraded",
    "Whether the check passed slower than its own latency_warn_ms (1) or not (0); "
    "no series for a check with no such limit",
    ["agent", "check", "type", "target"],
    registry=registry,
)

check_last_execution_time = Gauge(
    "luxswirl_check_last_execution_time",
    "The timestamp of the last check execution (Unix timestamp)",
    ["agent", "check", "type", "target"],
    registry=registry,
)

# HTTP-specific metrics
check_http_status_code = Gauge(
    "luxswirl_check_http_status_code",
    "HTTP status code for HTTP and JSON checks",
    ["agent", "check", "type", "target", "code"],
    registry=registry,
)

# DNS-specific metrics
check_dns_ttl = Gauge(
    "luxswirl_check_dns_ttl",
    "DNS record TTL in seconds",
    ["agent", "check", "target"],
    registry=registry,
)

check_dns_record_count = Gauge(
    "luxswirl_check_dns_record_count",
    "Number of DNS records returned",
    ["agent", "check", "target"],
    registry=registry,
)

# Database-specific metrics
check_db_connection_latency_seconds = Gauge(
    "luxswirl_check_db_connection_latency_seconds",
    "Database connection latency in seconds",
    ["agent", "check", "type", "target"],
    registry=registry,
)

check_db_query_latency_seconds = Gauge(
    "luxswirl_check_db_query_latency_seconds",
    "Database query execution latency in seconds",
    ["agent", "check", "type", "target"],
    registry=registry,
)

check_db_row_count = Gauge(
    "luxswirl_check_db_row_count",
    "Number of rows returned by database query",
    ["agent", "check", "type", "target"],
    registry=registry,
)

# ============================================================================
# AGENT METRICS
# ============================================================================

agent_up = Gauge(
    "luxswirl_agent_up",
    "Whether the agent is reporting (1 for up, 0 for down)",
    ["agent"],
    registry=registry,
)

agent_last_seen = Gauge(
    "luxswirl_agent_last_seen",
    "The timestamp when agent was last seen (Unix timestamp)",
    ["agent"],
    registry=registry,
)

agent_cpu_percent = Gauge(
    "luxswirl_agent_cpu_percent",
    "Agent CPU usage percentage",
    ["agent"],
    registry=registry,
)

agent_memory_mb = Gauge(
    "luxswirl_agent_memory_mb",
    "Agent memory usage in MB",
    ["agent"],
    registry=registry,
)

agent_queue_depth = Gauge(
    "luxswirl_agent_queue_depth",
    "Current result queue depth",
    ["agent"],
    registry=registry,
)

agent_queue_max_size = Gauge(
    "luxswirl_agent_queue_max_size",
    "Peak queue size since last heartbeat",
    ["agent"],
    registry=registry,
)

# What each agent holds on its disk, as its latest heartbeat said.
agent_stored_reports = Gauge(
    "luxswirl_agent_stored_reports",
    "Report batches stored on the agent, waiting to be sent",
    ["agent"],
    registry=registry,
)

agent_dead_letters = Gauge(
    "luxswirl_agent_dead_letters",
    "Report batches the server refused for good, kept on the agent",
    ["agent"],
    registry=registry,
)

# What keeps an agent from starting a check when it runs out: as its latest heartbeat
# said, and no series for an agent that did not say, one that is stopped included.
agent_subprocesses = Gauge(
    "luxswirl_agent_subprocesses",
    "Processes the agent has started that are still there, dead ones nobody cleared "
    "included",
    ["agent"],
    registry=registry,
)

agent_open_file_descriptors = Gauge(
    "luxswirl_agent_open_file_descriptors",
    "Files and sockets the agent holds open",
    ["agent"],
    registry=registry,
)

agent_file_descriptor_limit = Gauge(
    "luxswirl_agent_file_descriptor_limit",
    "The most files and sockets the agent may hold open",
    ["agent"],
    registry=registry,
)

agent_container_processes = Gauge(
    "luxswirl_agent_container_processes",
    "Processes and threads the agent's container holds, of its limit",
    ["agent"],
    registry=registry,
)

agent_container_process_limit = Gauge(
    "luxswirl_agent_container_process_limit",
    "The most processes and threads the agent's container may hold (pids_limit)",
    ["agent"],
    registry=registry,
)


@dataclass(eq=False)
class _AgentTotals(Collector):
    """A counter per agent whose value the agent keeps: its heartbeat carries the
    running total since its process started, so the value is set, never added to.
    It falls back when the agent restarts, which Prometheus reads as a reset."""

    name: str
    documentation: str
    _totals: dict[str, int] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        registry.register(self)

    def collect(self) -> Iterator[CounterMetricFamily]:
        family = CounterMetricFamily(self.name, self.documentation, labels=["agent"])
        for label, total in self._totals.items():
            family.add_metric([label], total)
        yield family

    def set(self, label: str, total: int) -> None:
        self._totals[label] = total

    def remove(self, label: str) -> None:
        self._totals.pop(label, None)


agent_checks_executed_total = _AgentTotals(
    "luxswirl_agent_checks_executed_total",
    "Total number of checks executed by agent",
)

agent_checks_succeeded_total = _AgentTotals(
    "luxswirl_agent_checks_succeeded_total",
    "Total number of successful checks",
)

agent_checks_failed_total = _AgentTotals(
    "luxswirl_agent_checks_failed_total",
    "Total number of failed checks",
)

agent_avg_check_duration_ms = Gauge(
    "luxswirl_agent_avg_check_duration_ms",
    "Average check duration in milliseconds",
    ["agent"],
    registry=registry,
)

agent_errors_total = Counter(
    "luxswirl_agent_errors_total",
    "Total number of errors reported by agent",
    ["agent"],
    registry=registry,
)

agent_warnings_total = Counter(
    "luxswirl_agent_warnings_total",
    "Total number of warnings reported by agent",
    ["agent"],
    registry=registry,
)

# Every metric labelled by an agent alone, and the agent whose figures each label
# written to them holds: they go when the agent does, or takes another name.
_AGENT_METRICS: tuple[Gauge | Counter | _AgentTotals, ...] = (
    agent_up,
    agent_last_seen,
    agent_cpu_percent,
    agent_memory_mb,
    agent_queue_depth,
    agent_queue_max_size,
    agent_stored_reports,
    agent_dead_letters,
    agent_subprocesses,
    agent_open_file_descriptors,
    agent_file_descriptor_limit,
    agent_container_processes,
    agent_container_process_limit,
    agent_checks_executed_total,
    agent_checks_succeeded_total,
    agent_checks_failed_total,
    agent_avg_check_duration_ms,
    agent_errors_total,
    agent_warnings_total,
)
_label_agents: dict[str, UUID] = {}


def _drop_agent_series(label: str) -> None:
    """Stop exporting every agent metric under `label`."""
    del _label_agents[label]
    for metric in _AGENT_METRICS:
        metric.remove(label)


def _show_or_drop(label: str, *figures: tuple[Gauge, int | None]) -> None:
    """Show each figure an agent reported; one it did not has no series."""
    for gauge, held in figures:
        if held is None:
            gauge.remove(label)
        else:
            gauge.labels(agent=label).set(held)


def _show_stored(label: str, reports: int | None, dead_letters: int | None) -> None:
    """Show what an agent holds on its disk. None is an agent from before it was
    reported: no series, never a 0."""
    _show_or_drop(
        label, (agent_stored_reports, reports), (agent_dead_letters, dead_letters)
    )


def _label_of(agent: Agent) -> str:
    """The label `agent`'s figures are written under now. Those another agent of the
    name wrote there are dropped: it was renamed, or deleted, since."""
    label = agent_label(agent.agent_name, agent.id)
    if _label_agents.get(label, agent.id) != agent.id:
        _drop_agent_series(label)
    _label_agents[label] = agent.id
    return label


# One exported series: its gauge and its label values.
type _Series = tuple[Gauge, tuple[str, ...]]


@dataclass
class _CheckSeries:
    """What one agent's results of one check wrote: the labels every one of its
    series carries, and each series."""

    agent: str
    check: str
    type: str
    target: str
    written: set[_Series] = field(default_factory=set)
    # When the newest result it shows was stored.
    at: datetime | None = None

    def export(
        self, gauge: Gauge, values: tuple[str, ...], reported: object, scale: float = 1
    ) -> None:
        """Set one of its series, unless what was reported is no figure."""
        value = _figure(reported)
        if value is None:
            return
        gauge.labels(*values).set(value / scale)
        if (gauge, values) not in self.written:
            self.written.add((gauge, values))
            writers = _series_writers.get((gauge, values), 0)
            _series_writers[gauge, values] = writers + 1

    def drop(self, gauge: Gauge) -> None:
        """Stop exporting its series of `gauge`, when it has any."""
        for written in {each for each in self.written if each[0] is gauge}:
            self.written.discard(written)
            _release(written)


# By the agent and the check that wrote them, so the series of either go with it.
_check_series: dict[tuple[UUID, UUID], _CheckSeries] = {}
# How many of those wrote each series: it goes with the last of them.
_series_writers: dict[_Series, int] = {}


def _release(series: _Series) -> None:
    """Stop exporting `series` for one of its writers: it goes with the last."""
    _series_writers[series] -= 1
    if _series_writers[series] == 0:
        del _series_writers[series]
        gauge, values = series
        gauge.remove(*values)


def _drop_check_series(key: tuple[UUID, UUID]) -> None:
    """Stop exporting what `key` wrote, but a series another key writes too."""
    for series in _check_series.pop(key).written:
        _release(series)


def _figure(value: object) -> float | None:
    """A figure an agent reported as a gauge takes it, or None when it is no number
    (null for a query that failed), which is no figure to export."""
    if not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError, OverflowError:
        return None


def _section(metrics: Mapping[str, object], kind: str) -> Mapping[str, object]:
    """The figures of `kind` in a result's metrics; none when it is no object."""
    section = metrics.get(kind)
    return section if isinstance(section, Mapping) else {}


# ============================================================================
# SYSTEM METRICS (server-wide aggregates, refreshed periodically)
# ============================================================================

database_size_bytes = Gauge(
    "luxswirl_database_size_bytes",
    "Total size of the LuxSwirl PostgreSQL database in bytes",
    registry=registry,
)

database_compression_ratio = Gauge(
    "luxswirl_database_compression_ratio",
    "Fraction of TimescaleDB chunks that are compressed (0.0-1.0)",
    registry=registry,
)

total_agents = Gauge(
    "luxswirl_total_agents",
    "Total number of registered agents (regardless of online status)",
    registry=registry,
)

active_agents = Gauge(
    "luxswirl_active_agents",
    "Number of agents seen within the configured timeout window",
    registry=registry,
)

total_checks = Gauge(
    "luxswirl_total_checks",
    "Total number of configured checks across all agents",
    registry=registry,
)

active_checks = Gauge(
    "luxswirl_active_checks",
    "Number of checks belonging to agents currently active",
    registry=registry,
)

check_results_total_approx = Gauge(
    "luxswirl_check_results_total_approx",
    "Approximate total rows in the check_results hypertable (TimescaleDB approximate_row_count)",
    registry=registry,
)

# ============================================================================
# OPERATIONAL METRICS (alerts, jobs, notifications, uptime)
# ============================================================================

alerts_enabled = Gauge(
    "luxswirl_alerts_enabled",
    "Number of alert rules currently enabled",
    registry=registry,
)

jobs_status_count = Gauge(
    "luxswirl_jobs_status_count",
    "Number of jobs in each lifecycle status",
    ["status"],
    registry=registry,
)

notifications_total = Gauge(
    "luxswirl_notifications_total",
    "Cumulative count of notification log entries by status",
    ["status"],
    registry=registry,
)

server_uptime_seconds = Gauge(
    "luxswirl_server_uptime_seconds",
    "Seconds since the server process started",
    registry=registry,
)


def agent_label(agent_name: str | None, agent_id: UUID) -> str:
    """The `agent` label value: its name, or its id while it has none.

    A registration can exist before it is named; labelling with the bare name
    exported every such agent as `agent="None"`, all of them in one series.
    """
    return agent_name or str(agent_id)


class MetricsCollectorCoreService:
    """In-memory Prometheus metrics collector."""

    @staticmethod
    def update_check_result(
        result: CheckResult,
        check: Check,
        agent: Agent,
    ) -> None:
        """
        Update check metrics when a new result arrives.

        This is called during ingestion (when agent reports results),
        NOT during Prometheus scrape.

        Args:
            result: Check result to record
            check: Check configuration
            agent: Agent that executed the check
        """
        agent_name = agent_label(agent.agent_name, agent.id)
        name = check.display_name
        kind = check.check_type
        target = target_origin(check.target)

        labels = (agent_name, name, kind, target)
        series = MetricsCollectorCoreService._export_run(
            (agent.id, check.id),
            labels,
            success=result.success,
            latency_ms=result.latency_ms,
            at=result.timestamp,
            warn_ms=check.latency_warn_ms,
        )
        written, export = series.written, series.export

        # The status of this run alone, none when it got none
        if kind in ANSWER_CHECK_TYPES:
            code = str(result.http_status_code) if result.http_status_code else None
            earlier = {
                series
                for series in written
                if series[0] is check_http_status_code and series[1][-1] != code
            }
            for series_written in earlier:
                _release(series_written)
            written -= earlier
            if code is not None:
                export(check_http_status_code, (*labels, code), 1)

        # Check-type-specific metrics from metrics JSON field

        # DNS metrics
        if kind == "dns":
            dns = _section(result.get_metrics(), kind)
            dns_labels = (agent_name, name, target)
            export(check_dns_ttl, dns_labels, dns.get("ttl"))
            export(check_dns_record_count, dns_labels, dns.get("record_count"))

        # Database metrics (MySQL/PostgreSQL)
        if kind in ("mysql", "postgres"):
            query = _section(result.get_metrics(), kind)
            export(
                check_db_connection_latency_seconds,
                labels,
                query.get("connection_latency_ms"),
                scale=1000,
            )
            export(
                check_db_query_latency_seconds,
                labels,
                query.get("query_latency_ms"),
                scale=1000,
            )
            export(check_db_row_count, labels, query.get("row_count"))

    @staticmethod
    def _export_run(
        key: tuple[UUID, UUID],
        labels: tuple[str, str, str, str],
        *,
        success: bool,
        latency_ms: float | None,
        at: datetime,
        warn_ms: int | None = None,
    ) -> _CheckSeries:
        """Show what every check's result has, for the agent and check of `key`,
        whose series start again when it was renamed, retyped or retargeted."""
        series = _check_series.get(key)
        if series is not None and labels != (
            series.agent,
            series.check,
            series.type,
            series.target,
        ):
            _drop_check_series(key)
            series = None
        if series is None:
            series = _check_series[key] = _CheckSeries(*labels)
        series.at = at
        series.export(check_success, labels, 1 if success else 0)
        series.export(check_up, labels, 1)  # Just received result, so it's up
        series.export(check_latency_seconds, labels, latency_ms, scale=1000)
        if warn_ms is not None:
            slow = success and over_limit(latency_ms, warn_ms)
            series.export(check_degraded, labels, 1 if slow else 0)
        else:
            series.drop(check_degraded)
        series.export(check_last_execution_time, labels, at.timestamp())
        return series

    @staticmethod
    def _show_heartbeat(
        row: SeriesName, written: Mapping[tuple[UUID, UUID], _CheckSeries]
    ) -> None:
        """Show a heartbeat as its page does: by its last result, however long ago
        and whatever it was called then, and not at all while it is unknown."""
        if row.only_agent_id is None or row.owner is None:
            return
        key = (row.only_agent_id, row.check_id)
        series = _check_series.get(key)
        if row.last_success is None or row.last_result_at is None:
            if series is not None and written.get(key) is series:
                _drop_check_series(key)
            return
        labels = (row.owner, row.name, row.type, target_origin(HEARTBEAT_TARGET))
        if series is None or series.at is None or series.at < row.last_result_at:
            series = MetricsCollectorCoreService._export_run(
                key,
                labels,
                success=row.last_success,
                latency_ms=None,
                at=row.last_result_at,
            )
        series.export(heartbeat_run_seconds, labels, row.last_run_seconds)

    @staticmethod
    def update_agent_status(agent: Agent) -> None:
        """
        Update agent status metrics.

        Called when agent heartbeat is received.

        Args:
            agent: Agent to update metrics for
        """
        label = _label_of(agent)
        labels = {"agent": label}

        # Online by the one liveness rule: last seen within its silence
        # threshold for its own heartbeat interval.
        is_up = agent_live(agent, utc_now())
        agent_up.labels(**labels).set(1 if is_up else 0)

        if agent.last_seen:
            agent_last_seen.labels(**labels).set(agent.last_seen.timestamp())

        _show_stored(label, agent.stored_reports_count, agent.dead_letter_count)

    @staticmethod
    def update_agent_metrics(metric: AgentMetric, agent: Agent) -> None:
        """
        Update agent health metrics.

        Called when agent reports health metrics.

        Args:
            metric: Agent metric data
            agent: Agent that reported the metrics
        """
        label = _label_of(agent)
        labels = {"agent": label}

        # Resource usage
        if metric.cpu_percent is not None:
            agent_cpu_percent.labels(**labels).set(metric.cpu_percent)
        if metric.memory_mb is not None:
            agent_memory_mb.labels(**labels).set(metric.memory_mb)

        # Queue health
        if metric.queue_depth is not None:
            agent_queue_depth.labels(**labels).set(metric.queue_depth)
        if metric.queue_max_size is not None:
            agent_queue_max_size.labels(**labels).set(metric.queue_max_size)

        _show_or_drop(
            label,
            (agent_subprocesses, metric.subprocess_count),
            (agent_open_file_descriptors, metric.open_file_descriptors),
            (agent_file_descriptor_limit, metric.fd_limit_soft),
        )

        # Check throughput: the agent's own running totals
        if metric.checks_executed is not None:
            agent_checks_executed_total.set(label, metric.checks_executed)
        if metric.checks_succeeded is not None:
            agent_checks_succeeded_total.set(label, metric.checks_succeeded)
        if metric.checks_failed is not None:
            agent_checks_failed_total.set(label, metric.checks_failed)

        # Average check duration
        if metric.avg_check_duration_ms is not None:
            agent_avg_check_duration_ms.labels(**labels).set(
                metric.avg_check_duration_ms
            )

    @staticmethod
    def show_container_processes(
        agent: Agent, held: int | None, limit: int | None
    ) -> None:
        """
        Show how many processes an agent's container holds, and of how many.

        Called once per heartbeat. Neither figure is stored, so after a server
        restart they are back with the agent's next heartbeat.

        Args:
            agent: Agent that reported them
            held: What it holds; None when it has no limit, or did not say
            limit: The most it may hold
        """
        _show_or_drop(
            _label_of(agent),
            (agent_container_processes, held),
            (agent_container_process_limit, limit),
        )

    @staticmethod
    def count_agent_errors(metric: AgentMetric, agent: Agent) -> None:
        """
        Add the errors and warnings a heartbeat reports since the one before.

        Called once per heartbeat, never on a rebuild: a stored heartbeat was
        counted when it arrived.

        Args:
            metric: The heartbeat's metric data
            agent: Agent that reported it
        """
        label = _label_of(agent)
        labels = {"agent": label}
        if metric.errors_count is not None and metric.errors_count > 0:
            agent_errors_total.labels(**labels).inc(metric.errors_count)
        if metric.warnings_count is not None and metric.warnings_count > 0:
            agent_warnings_total.labels(**labels).inc(metric.warnings_count)

    @staticmethod
    @spanned()
    async def refresh_agent_status(db: AsyncSession) -> None:
        """
        Refresh agent up/down status based on current time vs last_seen, and drop
        the series of every agent and check that is gone.

        Called on every Prometheus scrape to ensure up metric is current. Two narrow
        reads, every agent's liveness and every check's name and place; and, once a
        check placed by a selector has reported, who runs each (three at most).

        Args:
            db: Database session
        """
        # Judged below by what the database holds: only the series written before it
        # is read, since a report may write one meanwhile that the reads miss.
        labelled, written = dict(_label_agents), dict(_check_series)
        # Quick query - only get what we need
        agents = await AgentCRUD.get_liveness_rows(db)

        # Up by the one liveness rule every page reads: last seen within its
        # silence threshold for its own heartbeat interval.
        now = utc_now()
        labels = {
            row.agent_id: agent_label(row.agent_name, row.agent_id) for row in agents
        }
        # An agent archived, deleted or renamed since the last scrape is no
        # longer exported, so nothing reads it as down, nor its last figures as
        # today's, or as those of the agent that has its name now.
        for label, agent_id in labelled.items():
            if labels.get(agent_id) != label and _label_agents.get(label) == agent_id:
                _drop_agent_series(label)
        for row in agents:
            label = labels[row.agent_id]
            _label_agents[label] = row.agent_id
            agent_up.labels(agent=label).set(
                1 if seen_live(row.last_seen, row.heartbeat_interval, now) else 0
            )
            # What one that is stopped, or was renamed since, last said: no
            # heartbeat of its own writes them again.
            agent_last_seen.labels(agent=label).set(row.last_seen.timestamp())
            _show_stored(label, row.stored_reports_count, row.dead_letter_count)

        await MetricsCollectorCoreService._follow_checks(db, labels, written)

    @staticmethod
    @spanned()
    async def _follow_checks(
        db: AsyncSession,
        agent_labels: Mapping[UUID, str],
        written: Mapping[tuple[UUID, UUID], _CheckSeries],
    ) -> None:
        """Show each heartbeat as it stands, and drop from `written` the series of each check deleted, renamed, retyped or no longer run
        by the agent that wrote them, and those written under a name that is no
        longer that agent's (`agent_labels`, by id). A check given another target
        drops its old one's at its next result."""
        stored = {row.check_id: row for row in await CheckCRUD.list_series_names(db)}
        shared = any(
            check_id in stored and stored[check_id].only_agent_id is None
            for _agent_id, check_id in written
        )
        placement = await AgentAssignmentCoreService.placement(db) if shared else {}
        running = {
            (agent_id, check_id)
            for check_id, agent_ids in placement.items()
            for agent_id in agent_ids
        }

        def is_gone(key: tuple[UUID, UUID], series: _CheckSeries) -> bool:
            agent_id, check_id = key
            check = stored.get(check_id)
            return (
                check is None
                or (
                    # A heartbeat's results belong to the built-in row, which is no
                    # agent, so its label is never among the agents'.
                    check.type != CheckType.HEARTBEAT
                    and series.agent != agent_labels.get(agent_id)
                )
                or (series.check, series.type) != (check.name, check.type)
                or (
                    key not in running
                    if check.only_agent_id is None
                    else check.only_agent_id != agent_id
                )
            )

        for key, series in written.items():
            if _check_series.get(key) is not series:
                continue
            if is_gone(key, series):
                _drop_check_series(key)
            elif not stored[key[1]].has_limit:
                # Its limit was taken off: nothing is over it, or within it.
                series.drop(check_degraded)
        for row in stored.values():
            if row.type == CheckType.HEARTBEAT:
                MetricsCollectorCoreService._show_heartbeat(row, written)

    @staticmethod
    def update_system_metrics(metrics: dict[str, Any]) -> None:
        """
        Update server-wide aggregate gauges from a metrics dict.

        Expected dict keys (any may be omitted):
            - database_size_bytes: int
            - hypertable_chunks: list[{"total_chunks", "compressed_chunks", ...}]
            - agent_count: int
            - check_count: int
            - check_results_approx_rows: int
            - active_agent_count: int
            - active_check_count: int

        Args:
            metrics: Dict produced by collect_database_metrics()
        """
        if (
            "database_size_bytes" in metrics
            and metrics["database_size_bytes"] is not None
        ):
            database_size_bytes.set(metrics["database_size_bytes"])

        if "agent_count" in metrics and metrics["agent_count"] is not None:
            total_agents.set(metrics["agent_count"])

        if "check_count" in metrics and metrics["check_count"] is not None:
            total_checks.set(metrics["check_count"])

        if (
            "active_agent_count" in metrics
            and metrics["active_agent_count"] is not None
        ):
            active_agents.set(metrics["active_agent_count"])

        if (
            "active_check_count" in metrics
            and metrics["active_check_count"] is not None
        ):
            active_checks.set(metrics["active_check_count"])

        if (
            "check_results_approx_rows" in metrics
            and metrics["check_results_approx_rows"] is not None
        ):
            check_results_total_approx.set(metrics["check_results_approx_rows"])

        # TimescaleDB compression ratio: weighted average across all hypertables
        chunks_info = metrics.get("hypertable_chunks") or []
        total = sum(h.get("total_chunks", 0) or 0 for h in chunks_info)
        compressed = sum(h.get("compressed_chunks", 0) or 0 for h in chunks_info)
        if total > 0:
            database_compression_ratio.set(compressed / total)

    @staticmethod
    def update_operational_metrics(operational: dict[str, Any]) -> None:
        """
        Update fast-changing operational gauges from a metrics dict.

        Expected dict keys (any may be omitted):
            - alerts_enabled: int
            - job_status_counts: dict[str, int]  (e.g. {"pending": 3, "running": 1})
            - notification_status_counts: dict[str, int]  (e.g. {"sent": 100, "failed": 2})

        Args:
            operational: Dict produced by collect_operational_metrics()
        """
        if (
            "alerts_enabled" in operational
            and operational["alerts_enabled"] is not None
        ):
            alerts_enabled.set(operational["alerts_enabled"])

        # Always update server uptime when operational refresh runs
        server_uptime_seconds.set(time.monotonic() - _startup_monotonic)

        for status, count in (operational.get("job_status_counts") or {}).items():
            jobs_status_count.labels(status=status).set(count)

        for status, count in (
            operational.get("notification_status_counts") or {}
        ).items():
            notifications_total.labels(status=status).set(count)

    @staticmethod
    @spanned()
    async def can_refresh(db: AsyncSession) -> bool:
        """Whether `db` has its connection, waited for no longer than a scrape can. When
        not, the pool's figures alone are told: the rest could not be brought up to date,
        and an agent that went silent would read as up."""
        return await connected_within(db, CONNECT_WITHIN_SECONDS)

    @staticmethod
    def generate() -> bytes:
        """
        Generate Prometheus metrics in text format.

        This is called on Prometheus scrape and is instant (no DB query).

        Returns:
            Prometheus metrics in text format (bytes)
        """
        return generate_latest(registry)

    @staticmethod
    def generate_pool() -> bytes:
        """The connection pool's figures alone, in Prometheus text format."""
        return generate_latest(pool_registry)

    @staticmethod
    def pool_families() -> list[Metric]:
        """What `generate_pool` writes, as figures."""
        return list(pool_registry.collect())

    @staticmethod
    def families() -> list[Metric]:
        """What `generate` writes, as figures: for the OpenTelemetry export
        (`app/background/metrics_export_worker.py`), which computes none itself."""
        return list(registry.collect())

    @staticmethod
    @spanned()
    async def rebuild_from_database(
        db: AsyncSession, lookback_minutes: int = 10
    ) -> None:
        """
        Rebuild metrics from database on startup.

        Queries the database once to populate in-memory metrics with recent state.
        After this, metrics are updated via ingestion, not queries.

        Args:
            db: Database session
            lookback_minutes: How many minutes of recent data to load
        """
        logger.info("Rebuilding Prometheus metrics from database...")
        cutoff = utc_now() - timedelta(minutes=lookback_minutes)

        # Import here to avoid circular dependency

        # Get recent agents
        agents = await AgentCRUD.list_seen_since(db, cutoff)

        logger.info(
            "Found active agents",
            # post-db-filter: log field: every agent listed is iterated to rebuild its metrics
            extra={"agent_count": len(agents)},
        )

        # Update agent status
        for agent in agents:
            MetricsCollectorCoreService.update_agent_status(agent)

        # Latest agent metrics, one query for the whole fleet rather than one
        # per agent — this runs on every scrape.
        latest_metrics = await AgentCRUD.get_latest_metrics(
            db, [agent.id for agent in agents]
        )
        for agent in agents:
            latest_metric = latest_metrics.get(agent.id)
            if latest_metric:
                MetricsCollectorCoreService.update_agent_metrics(latest_metric, agent)

        # One query for the fleet's latest results, not one per agent. The
        # result rows carry their own agent_id, so map back rather than
        # nesting the read inside the agent loop.
        agents_by_id = {agent.id: agent for agent in agents}
        check_count = 0
        for (
            check_result,
            check,
        ) in await CheckResultCRUD.get_latest_results_for_agents_with_check(
            db, list(agents_by_id), cutoff
        ):
            reporting_agent = agents_by_id.get(check_result.agent_id)
            if reporting_agent is None:
                continue
            MetricsCollectorCoreService.update_check_result(
                check_result, check, reporting_agent
            )
            check_count += 1

        logger.info(
            "Metrics rebuilt",
            extra={
                # post-db-filter: log field: every agent listed was iterated
                "agent_count": len(agents),
                "check_count": check_count,
                "lookback_minutes": lookback_minutes,
            },
        )
