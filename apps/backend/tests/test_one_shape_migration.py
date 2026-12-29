"""Migration 049 gives a database made by 1.0.21 the defaults and constraint names every
later one has, and changes nothing in one that has them already."""

from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.db.database import engine
from app.models.agent_model import Agent
from app.models.base_model import Base
from app.models.check_result_model import CheckResult
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import CheckConstraint, Connection, event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/049_one_shape_for_every_database.py"
)
_FROZEN = "'2025-11-05 08:55:45.171826+00'::timestamp with time zone"


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rev", _REVISION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _upgrade(db: AsyncSession) -> list[str]:
    """Run it on a connection of its own, as alembic does, since it commits each change;
    the statements it changed the database with."""
    await db.commit()
    changes: list[str] = []

    def run(connection: Connection) -> None:

        def note(*args: Any) -> None:
            if args[2].startswith("ALTER"):
                changes.append(args[2])

        event.listen(connection, "before_cursor_execute", note)
        try:
            context = MigrationContext.configure(connection)
            with Operations.context(context), context.begin_transaction():
                _migration().upgrade()
        finally:
            event.remove(connection, "before_cursor_execute", note)

    async with engine.connect() as connection:
        await connection.run_sync(run)
    return changes


@pytest_asyncio.fixture
async def committed(worker_db: Any) -> AsyncIterator[AsyncSession]:
    """A session whose commits are real; the schema is today's again after the test."""
    async with worker_db() as db:
        try:
            yield db
        finally:
            await db.rollback()
            await _upgrade(db)


async def _names(db: AsyncSession) -> set[tuple[str, str]]:
    rows = await db.execute(
        text(
            "SELECT conrelid::regclass::text, conname::text FROM pg_constraint"
            " WHERE connamespace = current_schema()::regnamespace"
        )
    )
    return {(table, name) for table, name in rows}


async def _defaults(db: AsyncSession) -> set[str]:
    rows = await db.scalars(
        text(
            "SELECT column_default FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = 'agents'"
            " AND column_name IN ('first_seen', 'last_seen')"
        )
    )
    return set(rows)


async def _made_by_1_0_21(db: AsyncSession) -> None:
    """The database as that release makes it (read from one it made)."""
    for column in ("first_seen", "last_seen"):
        await db.execute(
            text(f"ALTER TABLE agents ALTER COLUMN {column} SET DEFAULT {_FROZEN}")
        )
    for table, old, new in _migration().RENAMED:
        await db.execute(text(f"ALTER TABLE {table} RENAME CONSTRAINT {new} TO {old}"))


async def test_a_database_made_by_1_0_21_is_as_every_other(
    committed: AsyncSession,
) -> None:
    db = committed
    today = await _names(db)
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    # Results of several days: the table's chunks are renamed with it.
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=utc_now() - timedelta(days=days),
        )
        for days in range(3)
    )
    await db.flush()
    await _made_by_1_0_21(db)
    assert await _defaults(db) == {_FROZEN}
    assert await _names(db) != today

    changes = await _upgrade(db)

    assert len(changes) == len(_migration().RENAMED) + 2
    assert await _defaults(db) == {"now()"}
    assert await _names(db) == today
    assert await db.scalar(select(func.count()).select_from(CheckResult)) == 3
    seen = await db.scalar(
        text(
            "INSERT INTO agents (id, future_refused_count) VALUES (gen_random_uuid(), 0)"
            " RETURNING last_seen"
        )
    )
    assert seen == await db.scalar(select(func.now()))
    # A second run finds nothing left to do.
    assert await _upgrade(db) == []


async def test_a_database_of_today_is_left_alone(committed: AsyncSession) -> None:
    db = committed
    before = await _names(db)

    assert await _upgrade(db) == []

    assert await _names(db) == before
    assert await _defaults(db) == {"now()"}


async def test_one_with_part_of_the_old_form_has_that_part_changed(
    committed: AsyncSession,
) -> None:
    db = committed
    today = await _names(db)
    await db.execute(text("ALTER TABLE jobs RENAME CONSTRAINT pk_jobs TO jobs_pkey"))

    changes = await _upgrade(db)

    assert changes == ["ALTER TABLE jobs RENAME CONSTRAINT jobs_pkey TO pk_jobs"]
    assert await _names(db) == today


def test_the_new_names_are_the_models_own() -> None:
    """A name the models do not have would be a third form."""
    models = {
        (table.name, str(constraint.name))
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
        if not isinstance(constraint, CheckConstraint)
    }
    renamed = {
        (table, new)
        for table, _, new in _migration().RENAMED
        # PostgreSQL's own cut of a long name ends in a digest, and a check's is given.
        if len(new) < 59 and not new.startswith("ck_")
    }
    assert renamed
    assert renamed <= models, renamed - models
    assert Agent.__tablename__ in {table for table, _ in renamed}
