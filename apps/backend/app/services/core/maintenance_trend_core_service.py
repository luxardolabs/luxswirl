"""
Maintenance trend core service - each day's wasted space and space given back, from what
the maintenance jobs' stored runs answered.

A run measures every table before it vacuums any, so a day's figure is what gathered
since the run before. A table's wasted space is its size times its share of dead rows: an
estimate, since a row's own size is not measured.
"""

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.display_settings import current_display_settings
from app.core.telemetry import spanned
from app.crud.scheduler_crud import JobConfigurationCRUD, JobExecutionCRUD
from app.db.defaults.scheduler_templates import MAINTENANCE_JOB
from app.schemas.database_maintenance_schema import MaintenanceTrend, TableWaste
from app.services.core.database_maintenance_core_service import (
    CYCLE_TABLES,
    FULL_VACUUM_JOB,
)

# As long as the scheduler's history is kept.
TREND_DAYS = 90


def _figure(value: object) -> float:
    """A number of a run's output; 0 for what is none."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return max(0.0, float(value))


def _wasted_mb(output: dict[str, Any]) -> dict[str, float]:
    """The space each table's dead rows took, as the run found it."""
    tables = output.get("tables")
    if not isinstance(tables, dict):
        return {}
    return {
        name: _figure(figures.get("size_mb"))
        * _figure(figures.get("dead_percent"))
        / 100
        for name, figures in tables.items()
        if isinstance(figures, dict)
    }


def _days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


class MaintenanceTrendCoreService:
    """Reads the maintenance jobs' history as a trend."""

    @staticmethod
    @spanned()
    async def trend(db: AsyncSession) -> MaintenanceTrend:
        """Every day from the first run kept to today, by the display timezone. A table
        that never had a dead row worth showing is left out, and so is a run dated after
        today, stored before the server's clock was set back."""
        zone = ZoneInfo(current_display_settings().timezone)
        now = utc_now()

        def day_of(at: datetime) -> date:
            return at.astimezone(zone).date()

        today = day_of(now)
        runs = [
            (job_key, day_of(started_at), output)
            for job_key, started_at, output in await JobExecutionCRUD.outputs_since(
                db,
                (MAINTENANCE_JOB, FULL_VACUUM_JOB),
                now - timedelta(days=TREND_DAYS),
            )
            if day_of(started_at) <= today
        ]
        cycles = [(day, output) for key, day, output in runs if key == MAINTENANCE_JOB]
        days = _days(runs[0][1], today) if runs else []
        at = {day: place for place, day in enumerate(days)}
        given = {MAINTENANCE_JOB: [0.0] * len(days), FULL_VACUUM_JOB: [0.0] * len(days)}
        for job_key, day, output in runs:
            given[job_key][at[day]] += _figure(output.get("space_reclaimed_mb"))
        wasted: dict[str, list[float | None]] = {
            table: [None] * len(days) for table in CYCLE_TABLES
        }
        ran = [False] * len(days)
        for day, output in cycles:
            ran[at[day]] = True
            for table, figure in _wasted_mb(output).items():
                if table in wasted:
                    most = wasted[table][at[day]]
                    wasted[table][at[day]] = round(max(most or 0.0, figure), 2)
        full = [round(mb, 2) for mb in given[FULL_VACUUM_JOB]]
        return MaintenanceTrend(
            days=[day.isoformat() for day in days],
            ran=[had or mb > 0 for had, mb in zip(ran, full, strict=True)],
            tables=[
                TableWaste(table=table, place=place, wasted_mb=wasted[table])
                for place, table in enumerate(CYCLE_TABLES)
                if any(wasted[table])
            ],
            given_back_mb=[round(mb, 2) for mb in given[MAINTENANCE_JOB]],
            given_back_full_mb=full,
        )

    @staticmethod
    @spanned()
    async def interval_hours(db: AsyncSession) -> int | None:
        """How often the maintenance job runs; None while it is off."""
        job = await JobConfigurationCRUD.get_by_job_key(db, MAINTENANCE_JOB)
        if job is None or not job.enabled:
            return None
        return (job.interval_seconds or 0) // 3600
