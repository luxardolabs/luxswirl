"""Migration 029 adds `check_results.error_kind` over compressed chunks, and
down then up again leaves an older row readable and writable."""

from __future__ import annotations

import importlib.util
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.shared.check_error import CheckFailureKind
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "029_check_result_error_kind.py"
)


async def _one_result(db: AsyncSession, *, age: timedelta, **row: Any):
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, check_type="http", target="https://x.example.net/"
    )
    db.add(check)
    await db.flush()
    result = make_check_result(
        check_id=check.id,
        agent_id=agent.id,
        timestamp=utc_now() - age,
        **row,
    )
    db.add(result)
    await db.flush()
    return check, result


# ── migration 029 on check_results with a compressed chunk ─────────────────


def _run(connection: Any, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev029", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, step)()


async def test_migration_029_down_and_up_over_a_compressed_chunk(
    db: AsyncSession,
) -> None:
    _, result = await _one_result(
        db,
        age=timedelta(days=20),
        success=False,
        error="old failure",
        error_kind=CheckFailureKind.TIMEOUT_ERROR.value,
    )
    result_id = result.id
    compressed = (
        await db.execute(
            text(
                "SELECT count(compress_chunk(c, if_not_compressed => true)) FROM "
                "show_chunks('check_results', older_than => interval '10 days') c"
            )
        )
    ).scalar_one()
    assert compressed >= 1

    await db.run_sync(lambda s: _run(s.connection(), "downgrade"))
    await db.run_sync(lambda s: _run(s.connection(), "upgrade"))

    kind = (
        await db.execute(
            text("SELECT error_kind FROM check_results WHERE id = :id"),
            {"id": result_id},
        )
    ).scalar_one()
    assert kind is None
    # A new row into the compressed range still inserts with a kind.
    await db.execute(
        text("UPDATE check_results SET error_kind = 'timeout_error' WHERE id = :id"),
        {"id": result_id},
    )
