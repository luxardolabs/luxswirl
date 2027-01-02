"""
Database maintenance: VACUUM, and the continuous aggregates' refresh.

Two scheduler jobs run it, so each has its history, its on and off, and a run by
hand on the Scheduler page.

`run_database_maintenance`, the cycle:

1. measure the large tables;
2. plain VACUUM a table past 10% or 1,000 dead rows, which locks nobody out;
3. refresh the TimescaleDB continuous aggregates: the hourly and daily ones, kept
   longer than the results, only from where the results are whole
   (`AggregateRefreshCoreService`), and rebuild hours the hourly one lacks while
   their results are there.

`run_full_vacuum`, off unless an admin turns its job on: VACUUM FULL, which gives a
table's space back to the disk and locks the table whole while it does, for a table
that is mostly dead rows, inside the hours the settings give it and never outside
them, by hand included.

Artifact and notification-log retention are the scheduler's cleanup jobs
(`cleanup_core_service`), which read the retention settings.

Each step is its own unit of work (`worker_session()` per step, or an AUTOCOMMIT
connection for VACUUM and the refresh), so one failing step is reported and the
rest still run. The SQL lives in `DatabaseMaintenanceCRUD`.
"""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.core.telemetry import record_exception_in_span, spanned
from app.crud.database_maintenance_crud import (
    CONTINUOUS_AGGREGATES,
    DatabaseMaintenanceCRUD,
)
from app.crud.scheduler_crud import JobConfigurationCRUD
from app.db import worker_session
from app.schemas.database_maintenance_schema import (
    MaintenanceReport,
    TableBloat,
    VacuumResult,
)
from app.services.core.aggregate_refresh_core_service import (
    DAILY,
    HOURLY,
    AggregateRefreshCoreService,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.background.db_maintenance")

# The tables a cycle measures and, past the thresholds, vacuums.
CYCLE_TABLES = (
    "check_results",
    "check_artifacts",
    "latest_pass_artifacts",
    "checks",
    "agents",
    "jobs",
    "notification_logs",
)

# Both: a small table is rewritten for nothing, and a large one with few dead rows
# is locked for nothing.
FULL_VACUUM_BLOAT_PCT = 50
FULL_VACUUM_DEAD_TUPLES = 10_000
# Either.
VACUUM_BLOAT_PCT = 10
VACUUM_DEAD_TUPLES = 1_000


# The scheduler job that is VACUUM FULL's switch, and the hours it may run in.
FULL_VACUUM_JOB = "full_vacuum"
# How long a table may stay locked by its rewrite. A run rewrites one table, so the
# job's own limit, an hour more, is left for counting rows before it.
FULL_VACUUM_SECONDS = 7200
FULL_VACUUM_START_HOUR = "database.full_vacuum_start_hour"
FULL_VACUUM_HOURS = "database.full_vacuum_hours"


def needs_vacuum(bloat: TableBloat) -> bool:
    """Whether the cycle vacuums the table."""
    return (
        bloat.bloat_percentage > VACUUM_BLOAT_PCT
        or bloat.dead_tuples > VACUUM_DEAD_TUPLES
    )


def needs_full_vacuum(bloat: TableBloat) -> bool:
    """Whether the table is large and mostly dead rows, so rewriting it pays."""
    return (
        bloat.bloat_percentage > FULL_VACUUM_BLOAT_PCT
        and bloat.dead_tuples > FULL_VACUUM_DEAD_TUPLES
    )


def in_hours(at: datetime, start_hour: int, hours: int) -> bool:
    """Whether `at`'s own clock is within `hours` hours from `start_hour`, past
    midnight included."""
    return (at.hour - start_hour) % 24 < hours


class DatabaseMaintenanceCoreService:
    """The maintenance cycle and its steps."""

    @staticmethod
    @spanned()
    async def measure_bloat(table: str) -> TableBloat:
        """Size, row count and dead/live tuples for `table` (read-only)."""
        async with worker_session() as db:
            size = await DatabaseMaintenanceCRUD.table_size_bytes(db, table)
            dead, live = await DatabaseMaintenanceCRUD.tuple_stats(db, table)
        rows = await DatabaseMaintenanceCRUD.row_count(table)
        return TableBloat(
            table=table,
            size_bytes=int(size or 0),
            row_count=rows,
            live_tuples=live,
            dead_tuples=dead,
        )

    @staticmethod
    @spanned()
    async def vacuum(table: str, *, full: bool) -> VacuumResult:
        """VACUUM (FULL) `table`; a failure is returned, not raised."""
        started = datetime.now(UTC)
        try:
            before, after = await DatabaseMaintenanceCRUD.vacuum(table, full=full)
        # swallowed-exceptions: per-table result: the failure is returned in the
        # report so the remaining tables still run.
        except Exception as exc:
            record_exception_in_span(exc)
            logger.exception("Error vacuuming table", extra={"table_name": table})
            return VacuumResult(
                table=table,
                full=full,
                duration_seconds=(datetime.now(UTC) - started).total_seconds(),
                error=type(exc).__name__,
            )
        return VacuumResult(
            table=table,
            full=full,
            duration_seconds=round((datetime.now(UTC) - started).total_seconds(), 2),
            size_before_bytes=before,
            size_after_bytes=after,
        )

    @staticmethod
    @spanned()
    async def refresh_aggregate(name: str) -> None:
        """Refresh one continuous aggregate as far back as it may be: the 5-minute
        one whole, since it is kept only as long as the results."""
        since = None
        if name in (HOURLY, DAILY):
            async with worker_session() as db:
                since = await AggregateRefreshCoreService.refresh_from(db, name)
        await DatabaseMaintenanceCRUD.refresh_continuous_aggregate(name, since)

    @staticmethod
    @spanned()
    async def rebuild_hourly_gaps() -> int:
        """Rebuild the hours `check_results_hourly` lacks while their results are
        there; how many spans of them."""
        async with worker_session() as db:
            gaps = await AggregateRefreshCoreService.hourly_gaps(db)
        for start, end in gaps:
            await DatabaseMaintenanceCRUD.rebuild_hourly_aggregate(start, end)
            logger.info(
                "Rebuilt hours of the hourly aggregate",
                extra={"since": start.isoformat(), "until": end.isoformat()},
            )
        return len(gaps)

    @staticmethod
    @spanned()
    async def _measure(report: MaintenanceReport, table: str) -> TableBloat | None:
        """Measure a table into the report; None, and reported, when it failed."""
        try:
            bloat = await DatabaseMaintenanceCoreService.measure_bloat(table)
        # swallowed-exceptions: per-table measurement; reported, the rest still run.
        except Exception as exc:
            record_exception_in_span(exc)
            logger.exception("Error calculating bloat", extra={"table_name": table})
            report.failures.append(f"bloat:{table}:{type(exc).__name__}")
            return None
        report.bloat.append(bloat)
        logger.info(
            "Table bloat report",
            extra={
                "table_name": table,
                "actual_size_mb": bloat.size_mb,
                "row_count": bloat.row_count,
                "bloat_percentage": bloat.bloat_percentage,
                "dead_tuples": bloat.dead_tuples,
            },
        )
        return bloat

    @staticmethod
    @spanned()
    async def _vacuum_into(
        report: MaintenanceReport, bloat: TableBloat, *, full: bool
    ) -> None:
        """Vacuum a measured table into the report."""
        result = await DatabaseMaintenanceCoreService.vacuum(bloat.table, full=full)
        report.vacuums.append(result)
        if result.error is not None:
            report.failures.append(f"vacuum:{bloat.table}:{result.error}")
            return
        logger.info(
            "VACUUM complete",
            extra={
                "table_name": bloat.table,
                "full": full,
                "bloat_pct": bloat.bloat_percentage,
                "dead_tuples": bloat.dead_tuples,
                "space_reclaimed_mb": result.space_reclaimed_mb,
                "duration_seconds": result.duration_seconds,
            },
        )

    @staticmethod
    @spanned()
    async def _full_vacuum_held(now: datetime) -> str | None:
        """Why VACUUM FULL may not run at `now`; None when it may."""
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, FULL_VACUUM_JOB)
            if job is None or not job.enabled:
                return "the job is off"
            start = await SettingsCoreService.get_setting(db, FULL_VACUUM_START_HOUR, 2)
            hours = await SettingsCoreService.get_setting(db, FULL_VACUUM_HOURS, 2)
            timezone = await SettingsCoreService.get_setting(
                db, "general.timezone", "UTC"
            )
        if in_hours(now.astimezone(ZoneInfo(timezone)), start, hours):
            return None
        until = (start + hours) % 24
        return f"outside its hours ({start:02d}:00-{until:02d}:00 {timezone})"

    @staticmethod
    @spanned()
    async def run_full_vacuum() -> MaintenanceReport:
        """VACUUM FULL one table that needs it; the next run, half an hour on, takes
        another. Each run looks in an order of its own, so a table it can never free
        (in use, or its dead rows held by an open transaction) keeps no other
        waiting. It asks whether it may before it measures a table and
        again before it locks one: counting a table's rows can outlast the hours, or
        the job's switch."""
        service = DatabaseMaintenanceCoreService
        report = MaintenanceReport(started_at=datetime.now(UTC))
        for table in random.sample(CYCLE_TABLES, len(CYCLE_TABLES)):
            report.skipped = await service._full_vacuum_held(datetime.now(UTC))
            if report.skipped is not None:
                break
            bloat = await service._measure(report, table)
            if bloat is None or not needs_full_vacuum(bloat):
                continue
            report.skipped = await service._full_vacuum_held(datetime.now(UTC))
            if report.skipped is not None:
                break
            try:
                async with asyncio.timeout(FULL_VACUUM_SECONDS):
                    await service._vacuum_into(report, bloat, full=True)
            except TimeoutError as exc:
                record_exception_in_span(exc)
                report.failures.append(f"vacuum:{table}:TimeoutError")
                report.skipped = await service._turn_full_vacuum_off(table)
            break
        return report

    @staticmethod
    @spanned()
    async def _turn_full_vacuum_off(table: str) -> str:
        """Turn the job off for a table it could not finish: the next try would lock
        it as long, for nothing. Why, as the run's report says it."""
        async with worker_session() as db:
            job = await JobConfigurationCRUD.lock(db, FULL_VACUUM_JOB)
            if job is not None:
                job.enabled = False
        logger.warning(
            "Full vacuum turned off: a table took too long",
            extra={"table_name": table, "limit_seconds": FULL_VACUUM_SECONDS},
        )
        return f"turned itself off: {table} was not done within its time"

    @staticmethod
    @spanned()
    async def run_cycle() -> MaintenanceReport:
        """One maintenance cycle (see the module docstring)."""
        report = MaintenanceReport(started_at=datetime.now(UTC))
        logger.info("Starting database maintenance cycle")

        for table in CYCLE_TABLES:
            await DatabaseMaintenanceCoreService._measure(report, table)
        for bloat in report.bloat:
            if needs_vacuum(bloat):
                await DatabaseMaintenanceCoreService._vacuum_into(
                    report, bloat, full=False
                )

        try:
            async with worker_session() as db:
                await AggregateRefreshCoreService.fit(db)
        # swallowed-exceptions: one step; reported, and each refresh below still
        # finds its own start.
        except Exception as exc:
            record_exception_in_span(exc)
            logger.exception("Error fitting the aggregates' refresh policies")
            report.failures.append(f"refresh_policies:{type(exc).__name__}")

        for name in CONTINUOUS_AGGREGATES:
            try:
                await DatabaseMaintenanceCoreService.refresh_aggregate(name)
            # swallowed-exceptions: one aggregate; reported, the others still refresh.
            except Exception as exc:
                record_exception_in_span(exc)
                logger.warning(
                    "Error refreshing continuous aggregate",
                    exc_info=True,
                    extra={"aggregate": name},
                )
                report.failures.append(f"refresh:{name}:{type(exc).__name__}")
            else:
                report.aggregates_refreshed.append(name)

        try:
            await DatabaseMaintenanceCoreService.rebuild_hourly_gaps()
        # swallowed-exceptions: one step; reported, the next cycle tries again.
        except Exception as exc:
            record_exception_in_span(exc)
            logger.exception("Error rebuilding hours of the hourly aggregate")
            report.failures.append(f"rebuild:{HOURLY}:{type(exc).__name__}")

        report.duration_seconds = round(
            (datetime.now(UTC) - report.started_at).total_seconds(), 2
        )
        logger.info(
            "Database maintenance cycle complete",
            extra={
                "total_reclaimed_mb": report.space_reclaimed_mb,
                "total_duration_seconds": report.duration_seconds,
                "aggregates_refreshed": len(report.aggregates_refreshed),
                "failures": len(report.failures),
            },
        )
        return report


async def run_database_maintenance() -> dict[str, Any]:
    """The scheduler job `database_maintenance`: one cycle, and what it did."""
    return (await DatabaseMaintenanceCoreService.run_cycle()).summary()


async def run_full_vacuum() -> dict[str, Any]:
    """The scheduler job `full_vacuum`: what it rewrote, or why it did not."""
    return (await DatabaseMaintenanceCoreService.run_full_vacuum()).summary()
