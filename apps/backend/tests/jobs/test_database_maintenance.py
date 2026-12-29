"""The database maintenance cycle against real TimescaleDB.

Two defects these pin:

* The continuous-aggregate refresh ran through an ordinary session, i.e. inside a
  transaction block, which TimescaleDB refuses (`refresh_continuous_aggregate()
  cannot run inside a transaction block`): that step failed on every cycle.
* VACUUM borrowed a connection from the app engine, whose 5-second
  `statement_timeout` guards the web path, so a VACUUM FULL of any real table
  was cancelled.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from app.crud.database_maintenance_crud import (
    CONTINUOUS_AGGREGATES,
    DatabaseMaintenanceCRUD,
)
from app.db import database as _database
from app.models.check_artifact_model import CheckArtifact
from app.models.enum_model import CheckArtifactType
from app.schemas.database_maintenance_schema import TableBloat
from app.services.core.cleanup_core_service import cleanup_check_artifacts
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService,
    needs_full_vacuum,
    needs_vacuum,
)
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

pytestmark = pytest.mark.integration

_OLD = datetime(2000, 1, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def app_engine(worker_db) -> AsyncIterator[AsyncEngine]:
    """The global app engine, bound to the test DB with the app's web-path
    timeout (shortened to 500 ms so a test can outlast it)."""
    engine = create_async_engine(
        WORKER_DATABASE_URL,
        connect_args={"server_settings": {"statement_timeout": "500"}},
    )
    saved = _database.engine
    _database.engine = engine
    try:
        yield engine
    finally:
        _database.engine = saved
        await engine.dispose()


def _bloat(live: int, dead: int) -> TableBloat:
    return TableBloat(
        table="checks", size_bytes=0, row_count=live, live_tuples=live, dead_tuples=dead
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("live", "dead", "vacuum", "full"),
    [
        (0, 0, False, False),
        (100, 5, False, False),
        (100, 12, True, False),  # 10.7% dead
        (1_000_000, 1_001, True, False),  # 0.1% but over 1,000 dead
        (10_000_000, 10_001, True, False),  # locked whole for 0.1%
        (100, 101, True, False),  # mostly dead, but nothing to give back
        (10_000, 20_000, True, True),  # large and mostly dead
    ],
)
def test_which_vacuum_a_table_needs(
    live: int, dead: int, vacuum: bool, full: bool
) -> None:
    assert needs_vacuum(_bloat(live, dead)) is vacuum
    assert needs_full_vacuum(_bloat(live, dead)) is full


@pytest.mark.unit
def test_bloat_of_an_empty_table_is_zero() -> None:
    assert _bloat(0, 0).bloat_percentage == 0.0


async def test_an_unknown_table_is_refused_before_any_sql(app_engine) -> None:
    with pytest.raises(ValueError, match="Invalid table name"):
        await DatabaseMaintenanceCRUD.vacuum("users; DROP TABLE users", full=False)


async def test_a_refresh_inside_a_transaction_is_what_failed(worker_db) -> None:
    """The old shape, kept as the reason the CRUD uses its own connection."""
    async with worker_db() as s:
        with pytest.raises(DBAPIError, match="cannot run inside a transaction block"):
            await s.execute(
                text(
                    "CALL refresh_continuous_aggregate('check_results_5min', NULL, NULL)"
                )
            )


async def test_every_continuous_aggregate_refreshes(app_engine) -> None:
    for name in CONTINUOUS_AGGREGATES:
        await DatabaseMaintenanceCRUD.refresh_continuous_aggregate(name)


async def test_vacuum_outlasts_the_web_timeout_then_restores_it(worker_db) -> None:
    """A VACUUM FULL of ~200k result rows cannot finish inside a 100 ms app
    timeout, so it succeeding proves its connection lifted the timeout, and the
    pooled connection reading 100 ms again proves the lift was reset."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        check = make_check(agent_id=agent.id)
        s.add(check)
        await s.flush()
        # The seed runs on the app's own sessions, whose 5 s statement timeout
        # a 200k-row insert outlasts; it is setup, not what is under test.
        await s.execute(text("SET LOCAL statement_timeout = 0"))
        await s.execute(
            text(
                "INSERT INTO check_results "
                "(id, timestamp, agent_id, check_id, success, latency_ms, error) "
                "SELECT gen_random_uuid(), now() - g * interval '1 second', :a, :c, "
                "true, 1.0, repeat('x', 200) FROM generate_series(1, 200000) g"
            ),
            {"a": agent.id, "c": check.id},
        )
        await s.commit()

    engine = create_async_engine(
        WORKER_DATABASE_URL,
        pool_size=1,
        max_overflow=0,
        connect_args={"server_settings": {"statement_timeout": "100"}},
    )
    saved = _database.engine
    _database.engine = engine
    try:
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            with pytest.raises(DBAPIError, match="statement timeout"):
                await conn.execute(text("VACUUM FULL check_results"))

        result = await DatabaseMaintenanceCoreService.vacuum("check_results", full=True)
        assert result.error is None, result.error

        async with engine.connect() as conn:  # the same pooled connection
            timeout = (await conn.execute(text("SHOW statement_timeout"))).scalar()
        assert timeout == "100ms"
    finally:
        _database.engine = saved
        await engine.dispose()


async def test_vacuum_reports_sizes(app_engine) -> None:
    result = await DatabaseMaintenanceCoreService.vacuum("jobs", full=True)
    assert result.error is None
    assert result.size_before_bytes is not None
    assert result.size_after_bytes is not None


async def test_a_vacuum_goes_through_each_chunk_once(worker_db, app_engine) -> None:
    """TimescaleDB takes a VACUUM to every chunk, and from version 18 on PostgreSQL does
    so too: a hypertable named plainly is gone through twice, its chunks locked twice."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        check = make_check(agent_id=agent.id)
        s.add(check)
        await s.flush()
        s.add(make_check_result(check_id=check.id, agent_id=agent.id))
        await s.commit()
    times = text(
        "SELECT vacuum_count, analyze_count FROM pg_stat_all_tables "
        "WHERE relid = (SELECT tableoid FROM check_results LIMIT 1)"
    )
    async with worker_db() as s:
        before = (await s.execute(times)).one()
    done = await DatabaseMaintenanceCoreService.vacuum("check_results", full=False)
    assert done.error is None
    async with worker_db() as s:
        after = (await s.execute(times)).one()

    assert (after[0] - before[0], after[1] - before[1]) == (1, 1)


async def test_a_full_vacuum_rewrites_every_chunk_and_keeps_its_rows(
    worker_db, app_engine
) -> None:
    """A hypertable's own VACUUM FULL names it with ONLY on PostgreSQL 18, and still has to
    reach each chunk, and what holds a compressed one's rows."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        check = make_check(agent_id=agent.id)
        s.add(check)
        await s.flush()
        noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
        s.add_all(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                timestamp=noon - timedelta(days=days, seconds=n),
                error="x" * 500,
            )
            for days in (0, 3, 9)
            for n in range(200)
        )
        await s.commit()
    async with worker_db() as s:
        await s.execute(
            text(
                "SELECT compress_chunk(c) FROM show_chunks("
                "'check_results', older_than => now() - interval '7 days') c"
            )
        )
        await s.execute(
            text("DELETE FROM check_results WHERE timestamp > now() - interval '2 days'")
        )
        await s.commit()
    files = text(
        "SELECT c.relname, pg_relation_filenode(c.oid) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = '_timescaledb_internal' AND c.relkind = 'r' "
        "AND c.relname LIKE '\\_hyper\\_' || (SELECT id FROM "
        "_timescaledb_catalog.hypertable WHERE table_name = 'check_results') || '\\_%'"
    )
    rows = text("SELECT count(*), sum(length(error)) FROM check_results")
    async with worker_db() as s:
        before = {name: file for name, file in await s.execute(files)}
        held = (await s.execute(rows)).one()

    done = await DatabaseMaintenanceCoreService.vacuum("check_results", full=True)

    assert done.error is None
    async with worker_db() as s:
        after = {name: file for name, file in await s.execute(files)}
        assert (await s.execute(rows)).one() == held == (400, 200_000)
    # The three days' chunks, and what holds the rows of the compressed one.
    assert len(before) == 4
    assert before.keys() == after.keys()
    assert [name for name in before if before[name] == after[name]] == []


async def test_measure_bloat_counts_the_rows(worker_db, app_engine) -> None:
    async with worker_db() as s:
        s.add(make_agent(agent_name="a1"))
        s.add(make_agent(agent_name="a2"))
        await s.commit()

    bloat = await DatabaseMaintenanceCoreService.measure_bloat("agents")

    assert bloat.table == "agents"
    assert bloat.row_count == 2
    assert bloat.size_bytes > 0


async def test_artifact_retention_deletes_old_keeps_recent(
    worker_db, app_engine
) -> None:
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        check = make_check(agent_id=agent.id)
        s.add(check)
        await s.flush()
        for created in (_OLD, datetime.now(UTC)):
            s.add(
                CheckArtifact(
                    id=uuid4(),
                    created_at=created,
                    check_id=check.id,
                    check_result_id=uuid4(),
                    check_result_timestamp=created,
                    artifact_type=CheckArtifactType.SCREENSHOT,
                    content_type="image/png",
                    filename="shot.png",
                    size_bytes=1,
                    data=b"x",
                )
            )
        await s.commit()

    assert (await cleanup_check_artifacts())["deleted"] == 1

    async with worker_db() as s:
        kept = (await s.execute(select(CheckArtifact.created_at))).scalars().all()
    assert len(kept) == 1 and kept[0] > _OLD


async def test_a_full_cycle_runs_every_step_clean(worker_db, app_engine) -> None:
    report = await DatabaseMaintenanceCoreService.run_cycle()

    assert report.failures == []
    assert report.aggregates_refreshed == list(CONTINUOUS_AGGREGATES)
    assert {b.table for b in report.bloat} >= {"check_results", "agents"}
