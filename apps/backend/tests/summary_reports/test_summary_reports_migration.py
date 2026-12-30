"""Migration 054 on a database in use: a release back loses the reports and the job that
would fail there, and coming forward again finds both tables empty."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.db.scheduler_init import init_scheduler_defaults
from app.models.scheduler_model import JobConfiguration
from app.models.summary_report_model import SummaryReport
from fixtures.summary_reports import make_report
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "054_summary_reports.py"
)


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


async def test_a_release_back_and_forward_again(db: AsyncSession) -> None:
    await init_scheduler_defaults(db)
    await make_report(db)
    jobs = select(JobConfiguration.job_key).where(
        JobConfiguration.job_key == "send_summary_reports"
    )
    assert await db.scalar(jobs) is not None

    await _run(db, "downgrade")
    tables = await db.run_sync(
        lambda session: inspect(session.connection()).get_table_names()
    )
    assert [name for name in tables if name.startswith("summary_report")] == []
    assert await db.scalar(jobs) is None

    await _run(db, "upgrade")
    assert await db.scalar(select(func.count()).select_from(SummaryReport)) == 0
