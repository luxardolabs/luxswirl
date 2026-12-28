"""Migrations 042 and 043 take everything they made back and nothing else, on a database
in use; 042 leaves the trigger's comment as the model has it, and moves the default no
form ever read to the one they all used."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.crud.alert_crud import AlertCRUD
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.enum_model import SchedulerJobCategory, SchedulerTriggerType
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.models.outside_watch_model import OutsideWatch
from app.models.platform_problem_model import PlatformProblem
from app.models.scheduler_model import JobConfiguration
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.alert_scene import open_wire
from fixtures.factories import make_alert
from fixtures.platform import make_platform, platform_alert
from sqlalchemy import func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

KEY = "alert.default_consecutive_failures"
_VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"
PROBLEMS, OUTSIDE = "042_platform_problems.py", "043_outside_watch.py"


async def _run(db: AsyncSession, step: str, revision: str = PROBLEMS) -> None:
    spec = importlib.util.spec_from_file_location("rev", _VERSIONS / revision)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(session: Any) -> None:
        with Operations.context(MigrationContext.configure(session.connection())):
            getattr(module, step)()

    await db.run_sync(run)


async def _has(db: AsyncSession) -> tuple[bool, bool]:
    """Whether the problems, and their column in the log, are there."""

    def look(session: Any) -> tuple[bool, bool]:
        found = inspect(session.connection())
        columns = {column["name"] for column in found.get_columns("notification_logs")}
        return found.has_table("platform_problems"), "platform_problem_id" in columns

    return await db.run_sync(look)


@pytest.mark.parametrize(("stored", "after"), [(1, 3), (3, 3), (5, 5)])
async def test_down_and_up_again(db: AsyncSession, stored: int, after: int) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    await _run(db, "downgrade")
    down = await _has(db)
    await db.execute(
        text("UPDATE settings SET value = CAST(:value AS json) WHERE key = :key"),
        {"key": KEY, "value": f'{{"value": {stored}, "type": "int"}}'},
    )
    await _run(db, "upgrade")
    db.expire_all()

    assert down == (False, False)
    assert await _has(db) == (True, True)
    assert await SettingsCoreService.get_setting(db, KEY, 0) == after
    comment = await db.scalar(
        text(
            "SELECT col_description('alerts'::regclass, attnum) FROM pg_attribute"
            " WHERE attrelid = 'alerts'::regclass AND attname = 'trigger_type'"
        )
    )
    assert comment == Alert.__table__.c.trigger_type.comment


async def test_down_and_up_again_with_rows_in_every_table(db: AsyncSession) -> None:
    """An install that used it all goes back a release and comes forward again: it loses
    the problems, the address, the alerts about LuxSwirl itself and the job that watches,
    which the release before cannot list or run, and no agent, provider or log row."""
    platform = await make_platform(db, container_process_limit=1000)
    alert, (provider,) = await platform_alert(db, "mail.example.test")
    provider.last_test_error = "HTTP 401"
    db.add(make_alert())
    db.add(
        JobConfiguration(
            job_key="watch_platform",
            function_name="watch_platform",
            display_name="Watch LuxSwirl Itself",
            category=SchedulerJobCategory.MONITORING,
            trigger_type=SchedulerTriggerType.INTERVAL,
            interval_seconds=60,
            enabled=True,
        )
    )
    db.add(OutsideWatch(url="https://hc.example.test/x", interval_minutes=5))
    for wire in open_wire():
        for held in (900, 900):
            await platform.watch(6, container_processes=held)
        assert wire.told() == ["down"]
    alert_id, log = alert.id, (await db.scalars(select(NotificationLog))).one().id

    for step, order in (
        ("downgrade", (OUTSIDE, PROBLEMS)),
        ("upgrade", (PROBLEMS, OUTSIDE)),
    ):
        for revision in order:
            await _run(db, step, revision)
    db.expunge_all()

    for model, left in (
        (Agent, 1),
        (NotificationProvider, 1),
        (Alert, 1),
        (JobConfiguration, 0),
        (NotificationLog, 1),
        (PlatformProblem, 0),
        (OutsideWatch, 0),
    ):
        assert await db.scalar(select(func.count()).select_from(model)) == left
    kept = await db.get(NotificationLog, log)
    assert kept is not None
    assert kept.platform_problem_id is None
    assert await AlertCRUD.list_platform(db) == []
    gone = await AlertCRUD.get_by_id(db, alert_id, include_deleted=True)
    assert gone is not None
    assert gone.is_deleted
