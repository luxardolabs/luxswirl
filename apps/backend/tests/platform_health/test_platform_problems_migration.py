"""Migration 043 takes everything it made back, leaves the trigger's comment as the
model has it, and moves the default no form ever read to the one they all used."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.alert_model import Alert
from app.services.core.settings_core_service import SettingsCoreService
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

KEY = "alert.default_consecutive_failures"
_REVISION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "043_platform_problems.py"
)


async def _run(db: AsyncSession, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev043", _REVISION)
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
