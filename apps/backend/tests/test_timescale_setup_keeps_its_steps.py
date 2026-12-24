"""A TimescaleDB setup step the database refuses (a table that already holds rows,
a feature its licence leaves out, a lock not free in time) undoes itself alone: the
steps before it stay done, as the log says, and the steps after it are still tried."""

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
            text("INSERT INTO check_artifacts (created_at) VALUES (now())")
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
