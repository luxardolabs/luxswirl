"""Migration 047 drops the mean no release wrote to a job's row, and its downgrade puts
the column back as the release before has it, with every job kept."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.enum_model import SchedulerJobCategory, SchedulerTriggerType
from app.models.scheduler_model import JobConfiguration
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[2]
    / "alembic/versions/047_drop_average_duration.py"
)
_COLUMN = "average_duration"


async def _run(db: AsyncSession, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev", _REVISION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(session: Any) -> None:
        with Operations.context(MigrationContext.configure(session.connection())):
            getattr(module, step)()

    await db.run_sync(run)


async def _column(db: AsyncSession) -> dict[str, Any] | None:
    def look(session: Any) -> dict[str, Any] | None:
        columns = inspect(session.connection()).get_columns("job_configurations")
        return next((dict(c) for c in columns if c["name"] == _COLUMN), None)

    return await db.run_sync(look)


async def test_a_jobs_row_holds_no_mean(db: AsyncSession) -> None:
    assert await _column(db) is None
    assert _COLUMN not in JobConfiguration.__table__.columns


async def test_down_and_up_again_keeps_every_job(db: AsyncSession) -> None:
    db.add(
        JobConfiguration(
            job_key="a_job",
            function_name="a_function",
            display_name="A Job",
            category=SchedulerJobCategory.CLEANUP,
            trigger_type=SchedulerTriggerType.MANUAL,
            total_runs=7,
        )
    )
    await db.flush()

    await _run(db, "downgrade")
    down = await _column(db)
    # What the release before reads as it starts.
    stored = (
        await db.execute(
            text("SELECT average_duration, total_runs FROM job_configurations")
        )
    ).one()
    await _run(db, "upgrade")

    assert down is not None
    assert down["nullable"]
    assert str(down["type"]) == "DOUBLE PRECISION"
    assert tuple(stored) == (None, 7)
    assert await _column(db) is None
    assert await db.scalar(select(JobConfiguration.total_runs)) == 7
