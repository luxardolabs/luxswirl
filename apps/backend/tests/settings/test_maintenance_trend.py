"""The Database Health page's two charts, from what the maintenance jobs' stored runs
answered, and the maintenance job's interval set in Settings, which a restart keeps."""

from __future__ import annotations

import html
import json
import re
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.display_settings import update_display_settings
from app.core.exceptions import ValidationException
from app.db.scheduler_init import init_scheduler_defaults
from app.models.enum_model import SchedulerExecutionStatus
from app.models.scheduler_model import JobConfiguration, JobExecution
from app.services.core.maintenance_trend_core_service import (
    MaintenanceTrendCoreService,
)
from app.services.core.settings_core_service import (
    MAINTENANCE_HOURS,
    SettingsCoreService,
)
from fixtures.envelope import api_body
from fixtures.mcp_wire import user_with_token
from fixtures.web_client import web_client_as
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

CYCLE, FULL = "database_maintenance", "full_vacuum"


@pytest.fixture(autouse=True)
def _utc() -> Any:
    update_display_settings(timezone="UTC")
    yield
    update_display_settings(timezone="America/Chicago")


async def _run(
    db: AsyncSession,
    job_key: str,
    days_ago: int,
    given: object = 0.0,
    **tables: tuple[object, object],
) -> None:
    """A stored run of the job, with each table's size in MB and its dead percent."""
    await _stored(
        db,
        job_key,
        days_ago,
        {
            "vacuumed": "none",
            "space_reclaimed_mb": given,
            "tables": {
                table: {"size_mb": mb, "rows": 1, "dead_rows": 1, "dead_percent": dead}
                for table, (mb, dead) in tables.items()
            },
            "errors": [],
        },
    )


async def _stored(
    db: AsyncSession, job_key: str, days_ago: int, output: dict[str, Any] | None
) -> None:
    db.add(
        JobExecution(
            id=uuid4(),
            job_key=job_key,
            job_name=job_key,
            started_at=utc_now() - timedelta(days=days_ago),
            status=SchedulerExecutionStatus.SUCCESS,
            output=output,
        )
    )
    await db.flush()


async def test_each_day_has_its_most_wasted_and_all_it_gave_back(
    db: AsyncSession,
) -> None:
    await _run(db, CYCLE, 4, 1.5, check_results=(200.0, 10.0), jobs=(1.0, 0.0))
    await _run(db, CYCLE, 4, 0.5, check_results=(200.0, 25.0))
    await _run(db, FULL, 2, 40.0, check_results=(200.0, 60.0))
    await _run(db, CYCLE, 0, 0.0, check_results=(160.0, 5.0), agents=(2.0, 50.0))
    # Another job's, one from before the window, and one that failed.
    await _run(db, "cleanup_old_sessions", 1, 9.0)
    await _run(db, CYCLE, 200, 9.0, checks=(9.0, 90.0))
    await _stored(db, CYCLE, 1, None)

    trend = await MaintenanceTrendCoreService.trend(db)

    today = utc_now().date()
    assert trend.days == [
        (today - timedelta(days=n)).isoformat() for n in range(4, -1, -1)
    ]
    assert {t.table: t.wasted_mb for t in trend.tables} == {
        "check_results": [50.0, None, None, None, 8.0],
        "agents": [None, None, None, None, 1.0],
    }
    assert trend.given_back_mb == [2.0, 0, 0, 0, 0]
    assert trend.given_back_full_mb == [0, 0, 40.0, 0, 0]
    assert trend.ran == [True, False, True, False, True]


async def test_a_run_that_grew_a_table_or_says_nonsense_draws_nothing_wrong(
    db: AsyncSession,
) -> None:
    await _run(db, CYCLE, 0, -3.0, check_results=("big", 10.0), checks=(None, True))
    await _stored(db, CYCLE, 0, {"tables": ["agents"]})
    await _stored(db, CYCLE, 0, {"tables": {"agents": 4}, "space_reclaimed_mb": "x"})

    trend = await MaintenanceTrendCoreService.trend(db)

    assert trend.tables == []
    assert trend.given_back_mb == [0.0]


async def test_a_table_keeps_its_place_whichever_are_drawn(db: AsyncSession) -> None:
    """Its color and marker go by it."""
    await _run(db, CYCLE, 0, 0.0, notification_logs=(10.0, 50.0))

    (table,) = (await MaintenanceTrendCoreService.trend(db)).tables

    assert (table.table, table.place) == ("notification_logs", 6)


async def _page(db: AsyncSession) -> str:
    async with web_client_as(db, "admin") as web:
        page = await web.get("/database-health")
    assert page.status_code == 200
    return page.text


async def test_the_page_carries_the_figures_drawn_and_in_words(
    db: AsyncSession,
) -> None:
    await init_scheduler_defaults(db)
    await _run(db, CYCLE, 1, 2.25, check_results=(200.0, 10.0))
    await _run(db, CYCLE, 0, 0.0, check_results=(100.0, 10.0), agents=(4.0, 50.0))

    page = await _page(db)

    found = re.search(r'id="maintenance-trend" data-points="([^"]*)"', page)
    assert found
    points = json.loads(html.unescape(found.group(1)))
    assert [t["wasted_mb"] for t in points["tables"]] == [[20.0, 10.0], [None, 2.0]]
    assert 'id="wasted-space-chart"' in page and 'id="given-back-chart"' in page
    table = page[page.index("The charts' figures") :]
    for said in ("check_results", "agents", "20.00", "2.25", "-</td>"):
        assert said in table
    assert "Database maintenance runs every 24 hours." in page
    assert "/settings/defaults#setting-database-maintenance_interval_hours" in page


async def test_the_page_before_a_run_and_with_the_job_off(db: AsyncSession) -> None:
    await init_scheduler_defaults(db)
    fresh = await _page(db)
    await db.execute(
        update(JobConfiguration)
        .where(JobConfiguration.job_key == CYCLE)
        .values(interval_seconds=3600)
    )
    hourly = await _page(db)
    await db.execute(
        update(JobConfiguration)
        .where(JobConfiguration.job_key == CYCLE)
        .values(enabled=False)
    )
    await _run(db, CYCLE, 0)
    off = await _page(db)

    assert "maintenance-trend" not in fresh and "Its first run draws" in fresh
    assert "runs every 1 hour." in hourly
    assert "Database maintenance is off" in off
    assert "No table had space to show" in off


async def test_a_run_dated_after_today_is_left_out(db: AsyncSession) -> None:
    """The server's clock ran ahead, and was set back since."""
    await init_scheduler_defaults(db)
    await _run(db, CYCLE, -2, given=9.0, check_results=(100, 50))
    alone = await MaintenanceTrendCoreService.trend(db)
    await _run(db, CYCLE, 1, given=1.5, check_results=(100, 20))
    beside = await MaintenanceTrendCoreService.trend(db)

    page = await _page(db)

    assert (alone.days, alone.tables) == ([], [])
    assert (len(beside.days), beside.given_back_mb) == (2, [1.5, 0.0])
    assert "maintenance-trend" in page


async def _job(db: AsyncSession) -> JobConfiguration:
    return (
        await db.scalars(
            select(JobConfiguration)
            .where(JobConfiguration.job_key == CYCLE)
            .execution_options(populate_existing=True)
        )
    ).one()


async def _start(db: AsyncSession) -> None:
    """What a start does with the job."""
    await init_scheduler_defaults(db)
    await SettingsCoreService.apply_maintenance_interval(db)


async def test_the_interval_set_on_the_page_holds_at_once_and_past_a_restart(
    db: AsyncSession,
) -> None:
    configured = settings.server.database_maintenance_interval_hours * 3600
    await SettingsCoreService.ensure_default_settings(db)
    await _start(db)
    assert (await _job(db)).interval_seconds == configured

    async with web_client_as(db, "admin") as web:
        saved = await web.post(
            f"/settings/{MAINTENANCE_HOURS}/update", data={"value": "6"}
        )
    assert saved.status_code == 200
    job = await _job(db)
    assert job.interval_seconds == 6 * 3600
    assert job.next_run_at is not None
    assert job.next_run_at <= utc_now() + timedelta(hours=6)

    await SettingsCoreService.ensure_default_settings(db)
    await _start(db)
    assert (await _job(db)).interval_seconds == 6 * 3600

    await SettingsCoreService.reset_setting(db, MAINTENANCE_HOURS)
    assert (await _job(db)).interval_seconds == configured


async def test_an_interval_out_of_range_is_refused_and_changes_nothing(
    db: AsyncSession,
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    await _start(db)
    before = (await _job(db)).interval_seconds

    for hours in (-1, 169):
        with pytest.raises(ValidationException):
            await SettingsCoreService.set_setting(db, MAINTENANCE_HOURS, hours)

    assert (await _job(db)).interval_seconds == before


async def test_the_admin_api_sets_it_too(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    await SettingsCoreService.ensure_default_settings(db)
    await _start(db)
    _, token = await user_with_token(db, "admin", ["*"])
    async with web_client_as(db, "admin") as web:
        answer = await web.put(
            f"/api/v1/admin/settings/{MAINTENANCE_HOURS}",
            json={"value": 48},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert answer.status_code == 200
    assert api_body(answer)["value"] == 48
    assert (await _job(db)).interval_seconds == 48 * 3600
