"""`alembic upgrade` converts the tables of results that hold rows and are not
TimescaleDB's yet (a first start that met a lock, a database that got the extension
late), once the revisions are done: with their rows, as the role that migrates, and so
that one cut off leaves the table as it was to the server that still runs."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from app.crud.timescale_crud import TimescaleCRUD
from app.db.database import init_timescale, one_off_session
from app.services.core.hypertable_core_service import HypertableCoreService
from fixtures.another_run import another_run
from fixtures.small_schema import PLAIN, URL, admin, chain, run_alembic, scalar, until
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.integration

_DAYS = 40
# As the migrations make them, as far as a conversion goes: with the tables that results
# refer to, and check_artifacts with nothing in it.
_TABLES = (
    "CREATE TABLE agents (id int PRIMARY KEY)",
    "CREATE TABLE checks (id int PRIMARY KEY)",
    "INSERT INTO agents VALUES (1)",
    "INSERT INTO checks VALUES (1)",
    "CREATE TABLE check_results (check_id int REFERENCES checks, agent_id int "
    "REFERENCES agents, success boolean, latency_ms double precision, "
    "timestamp timestamptz NOT NULL)",
    "CREATE TABLE agent_metrics (timestamp timestamptz NOT NULL)",
    "CREATE TABLE check_artifacts (check_id int, created_at timestamptz NOT NULL)",
    "INSERT INTO check_results SELECT 1, 1, true, day, now() - day * interval '1 day' "
    f"FROM generate_series(1, {_DAYS}) AS day",
    f"INSERT INTO agent_metrics SELECT now() FROM generate_series(1, {_DAYS})",
)
# An aggregate of somebody else's, in a schema that the role may not enter.
_HIDDEN = (
    "CREATE SCHEMA hidden",
    "CREATE TABLE hidden.power (timestamp timestamptz NOT NULL)",
    "SELECT create_hypertable('hidden.power', 'timestamp')",
    "CREATE MATERIALIZED VIEW hidden.hourly WITH (timescaledb.continuous) AS SELECT "
    "time_bucket('1 hour', timestamp) AS bucket, count(*) FROM hidden.power "
    "GROUP BY bucket WITH NO DATA",
    "SELECT add_continuous_aggregate_policy('hidden.hourly', "
    "start_offset => interval '1 day', end_offset => interval '1 hour', "
    "schedule_interval => interval '1 hour')",
)
_ONE_MORE = "INSERT INTO check_results VALUES (1, 1, true, 0, now())"
# Each row takes 10 ms more to convert.
_SLOW = (
    "CREATE FUNCTION slow(at timestamptz) RETURNS int IMMUTABLE LANGUAGE plpgsql AS "
    "$$ BEGIN PERFORM pg_sleep(0.01); RETURN 1; END $$",
    "INSERT INTO check_results SELECT 1, 1, true, 1, now() FROM generate_series(1, 2000)",
    "CREATE INDEX slowly ON check_results (slow(timestamp))",
)


@pytest_asyncio.fixture
async def filled(small: AsyncEngine, tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """The tables as plain ones that hold rows, and nothing left to migrate."""
    chain(small, tmp_path, ["SELECT 1"], patience=3.0)
    # Where TimescaleDB's own functions are, as in LuxSwirl's database.
    await admin(f"GRANT USAGE ON SCHEMA public TO {PLAIN}", *_HIDDEN)
    async with small.begin() as c:
        for statement in _TABLES:
            await c.execute(text(statement))
        await c.execute(text("INSERT INTO small.alembic_version VALUES ('r1')"))
    try:
        yield small
    finally:
        await admin("DROP SCHEMA hidden CASCADE")


def _in_one_line(said: str) -> str:
    """Alembic breaks what it says at the width of the terminal."""
    return " ".join(said.split())


async def _hypertables(small: AsyncEngine) -> set[str]:
    async with small.connect() as c:
        return set(
            await c.scalars(
                text(
                    "SELECT hypertable_name FROM timescaledb_information.hypertables "
                    "WHERE hypertable_schema = 'small'"
                )
            )
        )


async def test_an_upgrade_with_nothing_left_to_migrate_converts_them(
    filled: AsyncEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, said = await run_alembic(tmp_path)

    assert code == 0, said
    assert await _hypertables(filled) == {"check_results", "agent_metrics"}
    assert await scalar(filled, "SELECT count(*) FROM check_results") == _DAYS
    assert await scalar(filled, "SELECT count(*) FROM agent_metrics") == _DAYS
    assert "Converting check_results for TimescaleDB, with the rows it holds" in said
    assert "Results wait until it is done" in said
    assert "check_artifacts" not in said
    assert "restart one that runs" in said

    with caplog.at_level(logging.WARNING, logger="luxswirl.database"):
        await init_timescale(filled)
    assert caplog.messages == []
    made = "SELECT count(*) FROM timescaledb_information.continuous_aggregates "
    assert await scalar(filled, f"{made} WHERE view_schema = 'small'") == 3

    code, said = await run_alembic(tmp_path)
    assert code == 0, said
    assert "Convert" not in said
    assert "restart one that runs" not in said


async def test_a_run_says_again_that_the_server_is_to_be_restarted(
    filled: AsyncEngine, tmp_path: Path
) -> None:
    """The one that converted may have been killed before anybody restarted it."""
    assert (await run_alembic(tmp_path))[0] == 0
    code, said = await run_alembic(tmp_path)
    assert code == 0, said
    assert "Converting" not in said
    assert "restart one that runs" in said


@pytest.mark.parametrize("command", ["current", "history"])
async def test_a_command_that_reads_converts_nothing(
    filled: AsyncEngine, tmp_path: Path, command: str
) -> None:
    code, said = await run_alembic(tmp_path, command)
    assert code == 0, said
    assert await _hypertables(filled) == set()


async def test_an_upgrade_that_ends_before_the_newest_revision_converts_nothing(
    filled: AsyncEngine, tmp_path: Path
) -> None:
    (tmp_path / "versions" / "r2.py").write_text(
        "revision = 'r2'\ndown_revision = 'r1'\ndef upgrade():\n    pass\n"
    )
    code, said = await run_alembic(tmp_path, "upgrade", "r1")
    assert code == 0, said
    assert await _hypertables(filled) == set()


@pytest.mark.parametrize("stored", [_ONE_MORE, "INSERT INTO agents VALUES (2)"])
async def test_a_table_that_stays_in_use_ends_the_run_with_its_name(
    filled: AsyncEngine, tmp_path: Path, stored: str
) -> None:
    """Itself, or one that it refers to, before any of its rows is touched."""
    async with filled.begin() as c:
        await c.execute(text(stored))
        code, said = await run_alembic(tmp_path)
    assert code == 3, said
    assert "check_results stayed in use" in _in_one_line(said)
    assert "Converting" not in said
    assert await _hypertables(filled) == set()


async def test_what_the_database_refuses_is_said_and_changes_nothing(
    filled: AsyncEngine, tmp_path: Path
) -> None:
    async with filled.begin() as c:
        await c.execute(
            text("CREATE UNIQUE INDEX no_time ON check_results (latency_ms)")
        )
    code, said = await run_alembic(tmp_path)
    assert code == 3, said
    assert "check_results could not be converted" in _in_one_line(said)
    assert "cannot create a unique index" in _in_one_line(said)
    assert await _hypertables(filled) == set()


async def test_a_run_waits_for_another_that_migrates(
    filled: AsyncEngine, tmp_path: Path
) -> None:
    """Whose update of TimescaleDB would end the conversion."""
    with another_run() as ends:
        run = asyncio.create_task(run_alembic(tmp_path))
        await asyncio.sleep(1)
        assert await _hypertables(filled) == set()
        ends()
        code, said = await run
    assert code == 0, said
    assert await _hypertables(filled) == {"check_results", "agent_metrics"}


async def test_one_cut_off_leaves_the_table_as_it_was_within_seconds(
    filled: AsyncEngine, tmp_path: Path
) -> None:
    """The server that runs goes on storing results in it."""
    async with filled.begin() as c:
        for statement in _SLOW:
            await c.execute(text(statement))
    held = await scalar(filled, "SELECT count(*) FROM check_results")
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "alembic", "-c", str(tmp_path / "alembic.ini")),
        *("upgrade", "head"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=dict(os.environ),
    )
    try:
        assert process.stdout is not None
        async with asyncio.timeout(60):
            while b"Converting check_results" not in await process.stdout.readline():
                assert not process.stdout.at_eof()

        async def at_work() -> Any:
            async with one_off_session(URL.render_as_string(False)) as db:
                return await db.scalar(
                    text(
                        "SELECT pid FROM pg_stat_activity WHERE state = 'active' "
                        "AND query LIKE '%create_hypertable%' "
                        "AND pid <> pg_backend_pid()"
                    )
                )

        await until(at_work)
        await asyncio.sleep(1)
    finally:
        process.kill()
        await process.wait()
    cut_off = time.monotonic()

    async with filled.begin() as c:
        await c.execute(text("SET LOCAL lock_timeout = '15s'"))
        await c.execute(text(_ONE_MORE))
    assert time.monotonic() - cut_off < 15
    assert await _hypertables(filled) == set()
    assert await scalar(filled, "SELECT count(*) FROM check_results") == held + 1


async def test_a_database_without_timescaledb_has_nothing_to_convert(
    filled: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its catalog has none of what the rest asks."""

    async def has_none(db: AsyncSession) -> bool:
        return False

    monkeypatch.setattr(TimescaleCRUD, "has_timescaledb", has_none)
    url = filled.url.render_as_string(False)
    said: list[str] = []
    assert await HypertableCoreService.convert(url, said.append) == 0
    assert said == []
    assert not await HypertableCoreService.needs_a_start(url)
    assert await _hypertables(filled) == set()
