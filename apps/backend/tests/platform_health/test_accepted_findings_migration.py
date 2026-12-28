"""Migration 045 on a database in use: a release back loses what was accepted, and nothing
else, and coming forward again finds nothing accepted."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.crud.accepted_finding_crud import AcceptedFindingCRUD
from app.models.accepted_finding_model import AcceptedFinding
from app.models.alert_model import Alert
from app.models.enum_model import AlertingFinding
from fixtures.factories import make_agent, make_alert, make_check
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "045_accepted_findings.py"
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


async def _there(db: AsyncSession) -> bool:
    return await db.run_sync(
        lambda session: inspect(session.connection()).has_table("accepted_findings")
    )


async def _accept(db: AsyncSession, finding: AlertingFinding, **over: Any) -> None:
    await AcceptedFindingCRUD.put(
        db,
        finding,
        **{
            "check_ids": [],
            "accepted_by": "owner",
            "accepted_at": utc_now(),
            **over,
        },
    )


async def test_down_and_up_again_with_rows(db: AsyncSession) -> None:
    agent = make_agent()
    db.add_all([agent, make_alert()])
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    check_id = check.id
    await _accept(db, AlertingFinding.MISSING_NO_DATA)
    await _accept(db, AlertingFinding.UNCOVERED_CHECKS, check_ids=[check_id])
    await _run(db, "downgrade")
    assert not await _there(db)
    await _run(db, "upgrade")
    assert await _there(db)
    db.expunge_all()
    assert await db.scalar(select(func.count()).select_from(AcceptedFinding)) == 0
    assert await db.scalar(select(func.count()).select_from(Alert)) == 1
    # The table made again holds one row a finding, as the model's does.
    for _ in range(2):
        await _accept(db, AlertingFinding.UNCOVERED_CHECKS, check_ids=[check_id])
    (row,) = await AcceptedFindingCRUD.all(db)
    assert row.check_ids == [check_id]
