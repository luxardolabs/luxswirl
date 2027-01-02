"""What the TimescaleDB setup of a start makes of the tables it finds.

A step the database refuses (a feature its license leaves out, a lock not free in time)
undoes itself alone: the steps before it stay done, as the log says, and the steps after
it are still tried. A table that took rows before its step was done (a first start that
met a lock, a database that got the extension late) is converted with them, however long
that takes, and gets the aggregates the pages read."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.db.database import init_timescale
from fixtures._db_url import WORKER_DATABASE_URL
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

pytestmark = pytest.mark.integration

_SCHEMA = "timescale_setup_test"
_TABLES = (
    f"CREATE SCHEMA {_SCHEMA}",
    "CREATE TABLE check_results (check_id uuid, agent_id uuid, success boolean, "
    "latency_ms double precision, timestamp timestamptz NOT NULL)",
    "CREATE TABLE agent_metrics (timestamp timestamptz NOT NULL)",
    "CREATE TABLE check_artifacts (check_id uuid, created_at timestamptz NOT NULL)",
)


@pytest_asyncio.fixture
async def new_tables(real_commits: None) -> AsyncIterator[AsyncEngine]:
    """An engine that sees the three tables the setup converts as a new install
    has them: in a schema of their own, found before the suite's."""
    own = create_async_engine(
        WORKER_DATABASE_URL,
        connect_args={"server_settings": {"search_path": f"{_SCHEMA}, public"}},
    )
    try:
        async with own.begin() as conn:
            for statement in _TABLES:
                await conn.execute(text(statement))
        yield own
    finally:
        async with own.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE"))
        await own.dispose()


async def test_a_refused_step_leaves_the_others_done(
    new_tables: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    async with new_tables.begin() as conn:
        await conn.execute(
            text("CREATE UNIQUE INDEX no_time_in_it ON check_artifacts (check_id)")
        )

    with caplog.at_level(logging.INFO, logger="luxswirl.database"):
        await init_timescale(new_tables)

    async with new_tables.connect() as conn:
        tables = set(
            await conn.scalars(
                text(
                    "SELECT hypertable_name FROM timescaledb_information.hypertables "
                    "WHERE hypertable_schema = :schema"
                ),
                {"schema": _SCHEMA},
            )
        )
        kept = set(
            await conn.scalars(
                text(
                    "SELECT hypertable_name FROM timescaledb_information.jobs "
                    "WHERE proc_name = 'policy_retention' "
                    "AND hypertable_schema = :schema"
                ),
                {"schema": _SCHEMA},
            )
        )
    assert tables == {"check_results", "agent_metrics"}
    assert {"check_results", "agent_metrics"} <= kept
    said = [record.getMessage() for record in caplog.records]
    assert "Created TimescaleDB hypertable for check_results" in said
    assert "Created TimescaleDB hypertable for check_artifacts" not in said
    assert "TimescaleDB setup step failed" in said


_DAYS = 200
# A row a day of each table, so a chunk for each is made as it is converted.
_ROWS = (
    "INSERT INTO check_results (timestamp) "
    "SELECT now() - day * interval '1 day' FROM generate_series(1, :days) AS day",
    "INSERT INTO agent_metrics (timestamp) "
    "SELECT now() - day * interval '1 day' FROM generate_series(1, :days) AS day",
    "INSERT INTO check_artifacts (created_at) "
    "SELECT now() - day * interval '1 day' FROM generate_series(1, :days) AS day",
)
# Far less than the conversion takes, and far more than any other step.
_LIMIT_MS = 100


@pytest_asyncio.fixture
async def impatient(new_tables: AsyncEngine) -> AsyncIterator[AsyncEngine]:
    """An engine whose statements are cut off, as the server's are after 5 seconds."""
    own = create_async_engine(
        WORKER_DATABASE_URL,
        connect_args={
            "server_settings": {
                "search_path": f"{_SCHEMA}, public",
                "statement_timeout": str(_LIMIT_MS),
            }
        },
    )
    yield own
    await own.dispose()


async def test_tables_that_hold_rows_are_converted_with_them(
    new_tables: AsyncEngine,
    impatient: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with new_tables.begin() as conn:
        for rows in _ROWS:
            await conn.execute(text(rows), {"days": _DAYS})

    with caplog.at_level(logging.WARNING, logger="luxswirl.database"):
        await init_timescale(impatient)

    assert [
        getattr(r, "step", r.getMessage())
        for r in caplog.records
        if r.levelno >= logging.WARNING
    ] == []
    async with new_tables.connect() as conn:
        assert (
            await conn.scalar(
                text(
                    "SELECT count(*) FROM timescaledb_information.hypertables "
                    "WHERE hypertable_schema = :schema"
                ),
                {"schema": _SCHEMA},
            )
        ) == 3
        assert await conn.scalar(text("SELECT count(*) FROM check_results")) == _DAYS
        assert await conn.scalar(text("SELECT count(*) FROM agent_metrics")) == _DAYS
        assert await conn.scalar(text("SELECT count(*) FROM check_artifacts")) == _DAYS
        made = set(
            await conn.scalars(
                text(
                    "SELECT view_name FROM timescaledb_information.continuous_aggregates "
                    "WHERE view_schema = :schema"
                ),
                {"schema": _SCHEMA},
            )
        )
    assert made == {"check_results_5min", "check_results_hourly", "check_results_daily"}


async def test_a_database_without_the_aggregate_the_pages_read_says_so(
    new_tables: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    """A start goes on without it, and names what does not work."""
    async with new_tables.begin() as conn:
        await conn.execute(
            text("CREATE UNIQUE INDEX no_time_in_it ON check_results (check_id)")
        )

    with caplog.at_level(logging.ERROR, logger="luxswirl.database"):
        await init_timescale(new_tables)

    assert ["check_results_hourly is missing" in m for m in caplog.messages] == [True]
