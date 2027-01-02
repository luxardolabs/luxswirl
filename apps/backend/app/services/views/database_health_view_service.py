"""
Database health view service — context building for the database-health
admin pages.
"""

from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.db import pool_figures
from app.models.enum_model import StatementSort, options_for
from app.schemas.auth_schema import AuthedUser
from app.schemas.database_maintenance_schema import MaintenanceTrend
from app.schemas.setting_schema import DatabaseGrowthResponse
from app.schemas.timescale_policy_schema import PolicyTrouble
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.maintenance_trend_core_service import (
    MaintenanceTrendCoreService,
)
from app.services.core.statement_stats_core_service import StatementStatsCoreService
from app.services.core.timescale_core_service import TimescaleCoreService
from app.services.core.timescale_policy_core_service import (
    COMPRESSION,
    REFRESH,
    RETENTION,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.services.database_health")

# A statement longer than this is cut, and opens whole on a click.
_SUMMARY_LENGTH = 160


_POLICY_DOES = {
    RETENTION: "Delete old rows",
    COMPRESSION: "Compress",
    REFRESH: "Bring up to date",
}


def _policy_rows(trouble: PolicyTrouble | None) -> list[dict[str, Any]]:
    """TimescaleDB's policies that fail, a row each."""
    return [
        {
            "does": _POLICY_DOES[policy.proc],
            "relation": policy.relation,
            "failures": f"{policy.failures:,}",
            "since": policy.since,
            "error": MaintenanceJobCoreService.readable_error(policy.error)
            if policy.error
            else "The database recorded no reason",
        }
        for policy in (trouble.policies if trouble else ())
    ]


def _connections() -> str:
    """The server's own connections to the database, of the most it may hold."""
    pool = pool_figures()
    return f"{pool.in_use} of {pool.most}"


def _chart_data_url(request: Request) -> str:
    """The growth chart's data endpoint, resolved by route name. The chart's
    script reads it from the canvas (`data-url`), so the path has one home."""
    return str(request.app.url_path_for("database_health.chart_data"))


def _day_rows(trend: MaintenanceTrend) -> list[dict[str, Any]]:
    """The charts' figures as a table's rows, newest day first; a day nothing ran on
    is left out."""
    return [
        {
            "day": day,
            "wasted": [table.wasted_mb[at] for table in trend.tables],
            "given_back": trend.given_back_mb[at] + trend.given_back_full_mb[at],
        }
        for at, day in reversed(list(enumerate(trend.days)))
        if trend.ran[at]
    ]


async def _maintenance(db: AsyncSession, request: Request) -> dict[str, Any]:
    """What the maintenance jobs' runs say of each day, for the two charts and the
    table under them, and how often the maintenance job runs."""
    trend = await MaintenanceTrendCoreService.trend(db)
    return {
        "trend": trend,
        "trend_points": trend.model_dump(mode="json", exclude={"ran"}),
        "trend_columns": [
            {"label": "Day"},
            *({"label": table.table, "align": "right"} for table in trend.tables),
            {"label": "Given back", "align": "right"},
        ],
        "trend_rows": _day_rows(trend),
        "maintenance_hours": await MaintenanceTrendCoreService.interval_hours(db),
        "settings_url": f"{request.app.url_path_for('settings.defaults')}"
        "#setting-database-maintenance_interval_hours",
        "scheduler_url": str(request.app.url_path_for("scheduler.index")),
    }


def _statements_url(request: Request) -> str:
    """The slowest statements' fragment, which the page fetches once it is there."""
    return str(request.app.url_path_for("database_health.statements"))


def _duration(ms: float) -> str:
    """Milliseconds in the unit a reader compares by."""
    if ms < 10:
        return f"{ms:.2f} ms"
    if ms < 1000:
        return f"{ms:.0f} ms"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f} s"
    if seconds < 3600:
        return f"{seconds / 60:.1f} min"
    return f"{seconds / 3600:.1f} h"


class DatabaseHealthViewService:
    """View-layer wrapper for the database-health admin endpoints."""

    @staticmethod
    @spanned()
    async def build_health_page_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """Full-page context for /database-health."""
        health = await TimescaleCoreService.get_health_summary(db)
        return {
            "request": request,
            "current_user": current_user,
            "health": health,
            "policy_rows": _policy_rows(health["policy_trouble"]),
            "page_title": "Database Health & Metrics",
            "refresh_url": str(request.app.url_path_for("database_health.refresh")),
            "connections": _connections(),
            "chart_data_url": _chart_data_url(request),
            **await _maintenance(db, request),
            "statements_url": _statements_url(request),
        }

    @staticmethod
    @spanned()
    async def build_health_refresh_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """HTMX-partial context for /database-health/refresh."""
        health = await TimescaleCoreService.get_health_summary(db)
        return {
            "request": request,
            "current_user": current_user,
            "health": health,
            "policy_rows": _policy_rows(health["policy_trouble"]),
            "connections": _connections(),
            "chart_data_url": _chart_data_url(request),
            **await _maintenance(db, request),
            "statements_url": _statements_url(request),
        }

    @staticmethod
    @spanned()
    async def build_growth_chart_context(
        db: AsyncSession, request: Request, hours: int
    ) -> dict[str, Any]:
        """Context for the growth chart's data fragment: storage by table category.

        The points ride in the fragment's markup (a data attribute), which the
        chart's script parses; the route stays an HTML route.
        """
        data = await TimescaleCoreService.get_growth_chart_data(db, hours)
        chart = DatabaseGrowthResponse.model_validate({"data": data})
        return {
            "request": request,
            "chart_points": [point.model_dump() for point in chart.data],
        }

    @staticmethod
    @spanned()
    async def build_statements_context(
        db: AsyncSession, request: Request, sort: StatementSort
    ) -> dict[str, Any]:
        """Context for the slowest statements' fragment."""
        stats = await StatementStatsCoreService.overview(db, sort)
        reset_url = request.app.url_path_for("database_health.statements_reset")
        return {
            "request": request,
            "stats": stats,
            "rows": [
                {
                    "statement": row.statement,
                    "summary": f"{row.statement[:_SUMMARY_LENGTH]}…"
                    if len(row.statement) > _SUMMARY_LENGTH
                    else None,
                    "calls": f"{row.calls:,}",
                    "total": _duration(row.total_ms),
                    "mean": _duration(row.mean_ms),
                    "rows": f"{row.rows:,}",
                }
                for row in stats.statements
            ],
            "sort": sort,
            "sort_options": options_for(StatementSort),
            "statements_url": _statements_url(request),
            "reset_url": f"{reset_url}?sort={sort.value}",
        }

    @staticmethod
    @spanned()
    async def reset_statements(
        db: AsyncSession, request: Request, sort: StatementSort, user: AuthedUser
    ) -> dict[str, Any]:
        """Start the figures afresh; the fragment as it then is.

        Raises:
            StatementStatsUnavailableException: the database has none to reset.
        """
        await StatementStatsCoreService.start_afresh(db, user.username)
        return await DatabaseHealthViewService.build_statements_context(
            db, request, sort
        )
