"""What the TimescaleDB setup of a start makes of the tables it finds.

A step the database refuses (a feature its license leaves out, a lock not free in time)
undoes itself alone: the steps before it stay done, as the log says, and the steps after
it are still tried. A table that took rows before its step was done is left to the
migrations (`test_filled_tables_are_converted.py`), since nobody is answered while it is
converted: the log says how to have that done."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.db import database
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


async def _hypertables(new_tables: AsyncEngine) -> set[str]:
    async with new_tables.connect() as conn:
        return set(
            await conn.scalars(
                text(
                    "SELECT hypertable_name FROM timescaledb_information.hypertables "
                    "WHERE hypertable_schema = :schema"
                ),
                {"schema": _SCHEMA},
            )
        )


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]


async def test_a_start_converts_empty_tables_alone(
    new_tables: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    async with new_tables.begin() as conn:
        await conn.execute(text("INSERT INTO check_results (timestamp) VALUES (now())"))

    with caplog.at_level(logging.WARNING, logger="luxswirl.database"):
        await init_timescale(new_tables)

    assert await _hypertables(new_tables) == {"agent_metrics", "check_artifacts"}
    (said,) = _errors(caplog)
    assert "check_results_hourly is missing" in said
    assert "./setup.sh" in said
    assert "python -m alembic upgrade head" in said


async def test_a_start_names_a_filled_table_that_no_page_needs(
    new_tables: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    async with new_tables.begin() as conn:
        await conn.execute(text("INSERT INTO agent_metrics VALUES (now())"))

    with caplog.at_level(logging.WARNING, logger="luxswirl.database"):
        await init_timescale(new_tables)

    assert await _hypertables(new_tables) == {"check_results", "check_artifacts"}
    (said,) = _errors(caplog)
    assert said.startswith("agent_metrics took rows before TimescaleDB was set up")
    assert "./setup.sh" in said


async def test_a_start_goes_on_beside_a_table_that_is_held(
    new_tables: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As its conversion holds it, for minutes."""
    monkeypatch.setattr(database, "SETUP_LOCK_WAIT", "100ms")
    async with new_tables.begin() as holder:
        await holder.execute(text("LOCK TABLE agent_metrics"))
        with caplog.at_level(logging.WARNING, logger="luxswirl.database"):
            await init_timescale(new_tables)

    assert await _hypertables(new_tables) == {"check_results", "check_artifacts"}
    (said,) = _errors(caplog)
    assert said.startswith("agent_metrics took rows")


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
