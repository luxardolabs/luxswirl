"""TimescaleDB's jobs beside a backup. Dropping or compressing a chunk takes a lock that
shuts everybody out, on `checks` and `agents` too. pg_dump holds a lock on every table to
its end, so the job waits, and whoever reads the table waits behind it: the job gives up
soon, the reader goes on, and the job does its work once the backup is over.

The suite's database runs no worker of TimescaleDB's, so a job runs here as one runs it:
in a session of its owner that sets nothing itself. That a real worker takes the same
settings is tried on an install (tests/install/install_test.sh, operate).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from app.db.database import (
    JOB_LOCK_WAIT,
    bound_job_lock_waits,
    get_engine,
    one_off_session,
)
from app.services.core.settings_core_service import SettingsCoreService
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

pytestmark = pytest.mark.integration

Maker = async_sessionmaker[AsyncSession]

_OWNER = make_url(WORKER_DATABASE_URL)
# The policy of a chunk, by what it does and to which table or aggregate.
_JOB = text(
    """
    SELECT j.job_id FROM timescaledb_information.jobs j
    LEFT JOIN timescaledb_information.continuous_aggregates a
      ON a.materialization_hypertable_name = j.hypertable_name
    WHERE j.proc_name = :proc AND COALESCE(a.view_name, j.hypertable_name) = :relation
    """
)
_EVERY_TABLE = text(
    """
    SELECT c.oid::regclass::text FROM pg_class c
    WHERE c.relkind IN ('r', 'p') AND c.relnamespace NOT IN (
        'pg_catalog'::regnamespace, 'information_schema'::regnamespace)
    """
)
_CHUNKS = text(
    """
    SELECT count(*) FILTER (WHERE NOT k.is_compressed)
    FROM timescaledb_information.chunks k
    LEFT JOIN timescaledb_information.continuous_aggregates a
      ON a.materialization_hypertable_name = k.hypertable_name
    WHERE COALESCE(a.view_name, k.hypertable_name) = :relation
      AND k.range_end < now() - interval '30 days'
    """
)
_WAITS = text(
    """
    SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_stat_activity a USING (pid)
                   WHERE NOT l.granted AND l.mode = 'AccessExclusiveLock'
                     AND a.datname = current_database())
    """
)


@pytest_asyncio.fixture
async def workers(real_commits: None) -> AsyncIterator[AsyncEngine]:
    """Sessions as TimescaleDB's workers have them, after a start of the server."""
    await bound_job_lock_waits(get_engine())
    engine = create_async_engine(WORKER_DATABASE_URL, isolation_level="AUTOCOMMIT")
    try:
        yield engine
    finally:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    f'ALTER ROLE "{_OWNER.username}" IN DATABASE "{_OWNER.database}" '
                    "RESET lock_timeout"
                )
            )
        await engine.dispose()


@pytest_asyncio.fixture
async def old_rows(worker_db: Maker, workers: AsyncEngine) -> None:
    """Something of each kind that is due to be dropped or compressed."""
    agent = make_agent()
    async with worker_db() as db:
        db.add(agent)
        await db.flush()
        check = make_check(agent_id=agent.id)
        db.add(check)
        await db.flush()
        for days in (40, 500):
            at = datetime.now(UTC) - timedelta(days=days)
            db.add(
                make_check_result(check_id=check.id, agent_id=agent.id, timestamp=at)
            )
            await db.flush()
        await db.execute(
            text(
                "INSERT INTO check_artifacts (id, check_id, check_result_id, "
                "check_result_timestamp, artifact_type, content_type, filename, "
                "size_bytes, data, created_at) SELECT gen_random_uuid(), :check, "
                "gen_random_uuid(), at, 'screenshot', 'image/png', 'a.png', 1, 'a', at "
                "FROM (SELECT now() - interval '40 days' AS at) t"
            ),
            {"check": check.id},
        )
        await db.execute(
            text(
                "INSERT INTO agent_metrics (agent_id, timestamp) "
                "VALUES (:agent, now() - interval '40 days')"
            ),
            {"agent": agent.id},
        )
        await db.commit()
    async with workers.connect() as conn:
        await conn.execute(
            text(
                "CALL refresh_continuous_aggregate('check_results_hourly', NULL, NULL)"
            )
        )


@asynccontextmanager
async def _a_backup() -> AsyncIterator[AsyncConnection]:
    """What pg_dump holds from its first moment to its last."""
    engine = create_async_engine(WORKER_DATABASE_URL)
    try:
        async with engine.connect() as conn:
            for table in (await conn.scalars(_EVERY_TABLE)).all():
                await conn.execute(
                    text(f"LOCK TABLE ONLY {table} IN ACCESS SHARE MODE")
                )
            yield conn
    finally:
        await engine.dispose()


async def _run(workers: AsyncEngine, job: int) -> None:
    async with workers.connect() as conn:
        await conn.execute(text(f"CALL run_job({job})"))


async def _count_once_one_waits(relation: str) -> float:
    """How long a request's read of the table takes, begun while the job waits."""
    async with get_engine().connect() as watcher:
        async with asyncio.timeout(10):
            while not await watcher.scalar(_WAITS):
                await asyncio.sleep(0.02)
        began = time.monotonic()
        await watcher.execute(text(f"SELECT count(*) FROM {relation}"))
        return time.monotonic() - began


@pytest.mark.parametrize(
    ("proc", "relation", "read"),
    [
        ("policy_retention", "check_artifacts", "checks"),
        ("policy_retention", "agent_metrics", "agents"),
        ("policy_retention", "check_results", "agents"),
        ("policy_retention", "check_results_hourly", "check_results_hourly"),
        ("policy_compression", "check_results", "check_results"),
        ("policy_compression", "check_artifacts", "check_artifacts"),
    ],
)
async def test_a_job_that_meets_a_backup_lets_readers_go_on(
    old_rows: None, workers: AsyncEngine, proc: str, relation: str, read: str
) -> None:
    async with workers.connect() as conn:
        job = await conn.scalar(_JOB, {"proc": proc, "relation": relation})
        assert job is not None
        due = await conn.scalar(_CHUNKS, {"relation": relation})
        assert due

    async with _a_backup() as backup:
        running = asyncio.create_task(_run(workers, job))
        try:
            waited = await _count_once_one_waits(read)
        finally:
            done, _ = await asyncio.wait({running}, timeout=10)
            # One that did not give up waits for this.
            await backup.rollback()
            (ended,) = await asyncio.gather(running, return_exceptions=True)

    # Each chunk is waited for by itself: a reader passes between two.
    assert waited < 3.5
    assert done
    assert isinstance(ended, DBAPIError), ended
    assert "lock timeout" in str(ended.orig) or proc == "policy_compression"

    await _run(workers, job)
    async with workers.connect() as conn:
        left = await conn.scalar(_CHUNKS, {"relation": relation})
    assert left is not None
    assert left < due


@pytest.mark.parametrize(
    "key",
    [
        "database.artifacts_retention_days",
        "database.retention_days",
        "database.compress_after_days",
        "database.hourly_aggregate_retention_days",
    ],
)
async def test_a_setting_changed_during_a_backup_is_answered_at_once(
    old_rows: None, worker_db: Maker, key: str
) -> None:
    async with worker_db() as db:
        await SettingsCoreService.ensure_default_settings(db)
        await db.commit()
    async with _a_backup():
        began = time.monotonic()
        async with worker_db() as db:
            await SettingsCoreService.set_setting(db, key, 100)
            await db.commit()
        assert time.monotonic() - began < 2


async def test_only_the_databases_own_jobs_wait_as_long(workers: AsyncEngine) -> None:
    """The server's connections, and those of a migration, have no limit but their own."""
    shown = text("SHOW lock_timeout")
    async with workers.connect() as conn:
        assert await conn.scalar(shown) == JOB_LOCK_WAIT
    async with get_engine().connect() as conn:
        assert await conn.scalar(shown) == "0"
    async with one_off_session(WORKER_DATABASE_URL) as db:
        assert await db.scalar(shown) == "0"


async def test_a_second_start_writes_nothing(workers: AsyncEngine) -> None:
    written = text(
        "SELECT s.xmin::text FROM pg_db_role_setting s JOIN pg_database d "
        "ON d.oid = s.setdatabase WHERE d.datname = current_database()"
    )
    async with workers.connect() as conn:
        before = (await conn.scalars(written)).all()
        await bound_job_lock_waits(get_engine())
        assert (await conn.scalars(written)).all() == before
        assert len(before) == 1


async def test_a_role_that_may_not_be_set_is_told_of_and_no_reason_to_stop(
    workers: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.db.database.JOB_LOCK_WAIT", "no time at all")
    await bound_job_lock_waits(get_engine())
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        "TimescaleDB's jobs have no limit to how long they wait for a lock: one that "
        "meets a backup holds up whoever reads the table"
    ]
    async with workers.connect() as conn:
        assert await conn.scalar(text("SHOW lock_timeout")) == "2s"
