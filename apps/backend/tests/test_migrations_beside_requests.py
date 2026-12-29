"""The migrations run while the server of the release before answers: one that needs a
table a request uses gives way to it, and neither is ended by a deadlock."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.db.database import engine
from fixtures._db_url import WORKER_DATABASE_URL
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

pytestmark = pytest.mark.integration

# Migrations 048, which takes `agents` to refer to it, and 049, which changes many tables.
RUNS = "a4d7183f6e2c"
ONE_SHAPE = "c8b05e2d9f41"


def _config() -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", WORKER_DATABASE_URL)
    return config


async def _migrate(to: str) -> None:
    await asyncio.to_thread(command.upgrade, _config(), to)


async def _version() -> str:
    async with engine.connect() as c:
        return str(await c.scalar(text("SELECT version_num FROM alembic_version")))


@pytest_asyncio.fixture
async def before_both(worker_db: Any) -> AsyncIterator[None]:
    """The database before the two migrations, with the parts of a 1.0.21 one that the
    second changes on two tables a report uses."""
    before = ScriptDirectory.from_config(_config()).get_revision(RUNS).down_revision
    await asyncio.to_thread(command.downgrade, _config(), str(before))
    async with engine.begin() as c:
        for statement in (
            "ALTER TABLE agents RENAME CONSTRAINT pk_agents TO agents_pkey",
            "ALTER TABLE check_results RENAME CONSTRAINT pk_check_results"
            " TO check_results_pkey",
        ):
            await c.execute(text(statement))
    try:
        yield
    finally:
        await _migrate("head")


async def _use(connection: AsyncConnection, table: str) -> None:
    """Take `table` as an insert or an update of a row does."""
    await connection.execute(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE"))


async def test_a_report_that_uses_both_tables_crosses_with_no_migration(
    before_both: None,
) -> None:
    async def reports(stop: asyncio.Event) -> int:
        """One report after the other: its results, then its agent."""
        sent = 0
        while not stop.is_set():
            async with engine.begin() as c:
                await _use(c, "check_results")
                await asyncio.sleep(0.05)
                await _use(c, "agents")
            sent += 1
        return sent

    stop = asyncio.Event()
    running = [asyncio.create_task(reports(stop)) for _ in range(4)]
    await asyncio.sleep(0.3)
    try:
        await asyncio.wait_for(_migrate(ONE_SHAPE), 100)
    finally:
        stop.set()
        # A report the database ended raises here.
        sent = await asyncio.gather(*running)

    assert all(sent)
    assert await _version() == ONE_SHAPE
    async with engine.connect() as c:
        old = await c.scalar(
            text(
                "SELECT count(*) FROM pg_constraint"
                " WHERE conname IN ('agents_pkey', 'check_results_pkey')"
            )
        )
    assert old == 0


async def test_a_migration_waits_behind_a_long_write_without_holding_up_others(
    before_both: None,
) -> None:
    waits: list[float] = []
    async with engine.begin() as long_write:
        await _use(long_write, "agents")
        migration = asyncio.create_task(_migrate(ONE_SHAPE))
        until = time.monotonic() + 6
        while time.monotonic() < until:
            async with engine.begin() as c:
                began = time.monotonic()
                await _use(c, "agents")
                waits.append(time.monotonic() - began)
            await asyncio.sleep(0.05)
        assert not migration.done()
    await asyncio.wait_for(migration, 100)

    # It asked for the table more than once, and let these by each time.
    assert max(waits) < 4, waits
    assert await _version() == ONE_SHAPE
