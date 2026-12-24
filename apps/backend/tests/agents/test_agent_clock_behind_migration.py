"""Migration 032 adds the agent row's clock lag and a notification row's record of
whether anybody received it, and takes them away again.

The suite's schema is already at head, so this runs the revision itself, down
and up again, and reads what the database holds after each step.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.agent_model import Agent
from app.models.alert_decision_model import AlertDecisionCursor
from app.models.notification_log_model import NotificationLog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parent.parent.parent
    / "alembic"
    / "versions"
    / "032_agent_clock_behind.py"
)


def _run(connection: Any, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev032", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, step)()


async def _column(db: AsyncSession, table: str, name: str) -> tuple[Any, ...] | None:
    """The column's type, whether it is NOT NULL, and its comment."""
    row = (
        await db.execute(
            text(
                "SELECT format_type(atttypid, atttypmod), attnotnull,"
                " col_description(attrelid, attnum) FROM pg_attribute"
                " WHERE attrelid = to_regclass(:table) AND attname = :name"
                " AND NOT attisdropped"
            ),
            {"table": table, "name": name},
        )
    ).one_or_none()
    return None if row is None else tuple(row)


async def test_the_columns_go_and_come_back(db: AsyncSession) -> None:
    await db.run_sync(lambda s: _run(s.connection(), "downgrade"))
    assert await _column(db, "agents", "clock_behind_seconds") is None
    assert await _column(db, "notification_logs", "reached") is None
    before = await _column(db, "alert_decision_cursors", "decided_through")

    await db.run_sync(lambda s: _run(s.connection(), "upgrade"))
    assert await _column(db, "agents", "clock_behind_seconds") == (
        "bigint",
        False,
        Agent.__table__.c.clock_behind_seconds.comment,
    )
    assert await _column(db, "notification_logs", "reached") == (
        "boolean",
        False,
        NotificationLog.__table__.c.reached.comment,
    )
    after = await _column(db, "alert_decision_cursors", "decided_through")
    assert after is not None and after != before
    assert after[2] == AlertDecisionCursor.__table__.c.decided_through.comment
