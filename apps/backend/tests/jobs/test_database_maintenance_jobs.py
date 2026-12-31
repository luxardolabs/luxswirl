"""Database maintenance as scheduler jobs: the cycle, and VACUUM FULL.

VACUUM FULL locks a table whole while it rewrites it, so it runs only while its job
is on and within its hours, a run by hand included, and the cycle never does it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.crud.database_maintenance_crud import DatabaseMaintenanceCRUD
from app.db import worker_session
from app.db.scheduler_init import init_scheduler_defaults
from app.main import app
from app.models.enum_model import SchedulerExecutionStatus
from app.models.scheduler_model import JobConfiguration, JobExecution
from app.schemas.database_maintenance_schema import TableBloat
from app.services.core import (
    database_maintenance_core_service as maintenance_service,
)
from app.services.core import (
    settings_core_service,
)
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.database_maintenance_core_service import (
    FULL_VACUUM_HOURS,
    FULL_VACUUM_JOB,
    FULL_VACUUM_START_HOUR,
    DatabaseMaintenanceCoreService,
    in_hours,
)
from app.services.core.scheduler_core_service import SchedulerCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

type Maker = async_sessionmaker[AsyncSession]
type Vacuums = list[tuple[str, bool]]
CYCLE_JOB = "database_maintenance"


@pytest.fixture
def vacuums(monkeypatch: pytest.MonkeyPatch) -> Vacuums:
    """Each VACUUM asked for, in order: `jobs` and `agents` are large and mostly
    dead, `checks` has some dead rows, and the rest are clean."""
    asked: Vacuums = []
    dead = {"jobs": 50_000, "agents": 50_000, "checks": 2_000}

    async def measure(table: str) -> TableBloat:
        return TableBloat(
            table=table,
            size_bytes=1024,
            row_count=10_000,
            live_tuples=10_000,
            dead_tuples=dead.get(table, 0),
        )

    async def vacuum(table: str, *, full: bool) -> tuple[int, int]:
        asked.append((table, full))
        return 2 * 1024 * 1024, 1024 * 1024

    monkeypatch.setattr(
        DatabaseMaintenanceCoreService, "measure_bloat", staticmethod(measure)
    )
    monkeypatch.setattr(DatabaseMaintenanceCRUD, "vacuum", staticmethod(vacuum))
    # Full Vacuum's own order is another each run; here it is the tables' own.
    monkeypatch.setattr(maintenance_service.random, "sample", lambda all_, _: all_)
    return asked


async def _seed(
    maker: Maker, *, on: bool, start_hour: int = 0, hours: int = 24
) -> None:
    async with worker_session() as db:
        await SettingsCoreService.ensure_default_settings(db)
        await init_scheduler_defaults(db)
        await SettingsCoreService.set_setting(db, FULL_VACUUM_START_HOUR, start_hour)
        await SettingsCoreService.set_setting(db, FULL_VACUUM_HOURS, hours)
        if on:
            await SchedulerCoreService().set_job_enabled(db, FULL_VACUUM_JOB, True)


async def _by_hand(job_key: str) -> dict[str, Any]:
    """Run the job as the Run button does; what its history keeps."""
    service = SchedulerCoreService()
    ran = await service.execute_job_synchronously(job_key)
    _, (recorded, *_) = await service.get_job_history(job_key)
    assert recorded.id == ran.execution_id
    assert recorded.output is not None
    return recorded.output


def _hour(offset: int) -> int:
    return (datetime.now(UTC).hour + offset) % 24


async def test_the_cycle_never_locks_a_table_and_its_history_says_what_it_did(
    worker_db: Maker, vacuums: Vacuums
) -> None:
    await _seed(worker_db, on=True)

    output = await _by_hand(CYCLE_JOB)

    assert vacuums == [("checks", False), ("agents", False), ("jobs", False)]
    assert output["vacuumed"] == "checks, agents, jobs"
    assert output["space_reclaimed_mb"] == 3.0
    assert output["tables"]["jobs"]["dead_rows"] == 50_000
    assert output["aggregates_refreshed"] == 3
    assert output["errors"] == []


async def test_full_vacuum_is_off_until_turned_on_by_hand_included(
    worker_db: Maker, vacuums: Vacuums
) -> None:
    await _seed(worker_db, on=False)

    output = await _by_hand(FULL_VACUUM_JOB)

    assert vacuums == []
    assert output["skipped"] == "the job is off"


async def test_full_vacuum_waits_for_its_hours_by_hand_included(
    worker_db: Maker, vacuums: Vacuums
) -> None:
    await _seed(worker_db, on=True, start_hour=_hour(3), hours=1)

    output = await _by_hand(FULL_VACUUM_JOB)

    assert vacuums == []
    assert output["skipped"].startswith("outside its hours (")


async def test_full_vacuum_within_its_hours_rewrites_one_mostly_dead_table_a_run(
    worker_db: Maker, vacuums: Vacuums, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So how long one may take is its own, and never what another left of a run."""
    await _seed(worker_db, on=True, start_hour=_hour(0), hours=2)

    output = await _by_hand(FULL_VACUUM_JOB)

    assert vacuums == [("agents", True)]
    assert output["vacuumed"] == "agents"
    assert "skipped" not in output

    measure = DatabaseMaintenanceCoreService.measure_bloat

    async def agents_clean(table: str) -> TableBloat:
        bloat = await measure(table)
        return (
            bloat.model_copy(update={"dead_tuples": 0}) if table == "agents" else bloat
        )

    monkeypatch.setattr(
        DatabaseMaintenanceCoreService, "measure_bloat", staticmethod(agents_clean)
    )
    await _by_hand(FULL_VACUUM_JOB)

    assert vacuums == [("agents", True), ("jobs", True)]


async def test_a_table_full_vacuum_can_never_free_keeps_no_other_waiting(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In use whenever it comes, say: every run ends on the one table it tried."""
    tried: list[str] = []

    async def measure(table: str) -> TableBloat:
        dead = 50_000 if table in ("agents", "jobs") else 0
        return TableBloat(
            table=table, size_bytes=1, row_count=1, live_tuples=1, dead_tuples=dead
        )

    async def in_use(table: str, *, full: bool) -> tuple[int, int]:
        tried.append(table)
        raise RuntimeError("canceling statement due to lock timeout")

    monkeypatch.setattr(
        DatabaseMaintenanceCoreService, "measure_bloat", staticmethod(measure)
    )
    monkeypatch.setattr(DatabaseMaintenanceCRUD, "vacuum", staticmethod(in_use))
    await _seed(worker_db, on=True)

    for _ in range(40):
        await DatabaseMaintenanceCoreService.run_full_vacuum()

    assert len(tried) == 40
    assert set(tried) == {"agents", "jobs"}


async def test_full_vacuum_turned_off_while_a_table_is_counted_leaves_it_alone(
    worker_db: Maker, vacuums: Vacuums, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(worker_db, on=True)
    measure = DatabaseMaintenanceCoreService.measure_bloat

    async def meanwhile_off(table: str) -> TableBloat:
        if table == "agents":
            async with worker_session() as db:
                await SchedulerCoreService().set_job_enabled(db, FULL_VACUUM_JOB, False)
        return await measure(table)

    monkeypatch.setattr(
        DatabaseMaintenanceCoreService, "measure_bloat", staticmethod(meanwhile_off)
    )

    output = await _by_hand(FULL_VACUUM_JOB)

    assert vacuums == []
    assert output["skipped"] == "the job is off"


async def test_a_run_by_hand_held_back_says_why_at_once(worker_db: Maker) -> None:
    await _seed(worker_db, on=False)

    ran = await SchedulerCoreService().execute_job_synchronously(FULL_VACUUM_JOB)

    assert ran.output is not None
    assert ran.output["skipped"] == "the job is off"
    message, kind = ran.toast
    assert message.endswith("- the job is off")
    assert kind == "warning"


@pytest.mark.parametrize("by_hand", [False, True], ids=["scheduled", "by hand"])
async def test_full_vacuum_gives_up_a_table_it_cannot_finish_and_turns_off(
    worker_db: Maker, vacuums: Vacuums, monkeypatch: pytest.MonkeyPatch, by_hand: bool
) -> None:
    """Another try would lock it as long, for nothing."""

    async def slow(table: str, *, full: bool) -> tuple[int, int]:
        vacuums.append((table, full))
        await asyncio.sleep(30)
        return 1, 1

    monkeypatch.setattr(DatabaseMaintenanceCRUD, "vacuum", staticmethod(slow))
    monkeypatch.setattr(maintenance_service, "FULL_VACUUM_SECONDS", 1)
    await _seed(worker_db, on=True)
    service = SchedulerCoreService()

    if by_hand:
        ran = await service.execute_job_synchronously(FULL_VACUUM_JOB)
        assert "with errors" in ran.toast[0]
        assert "turned itself off" in ran.toast[0]
    else:
        async with worker_db() as s:
            await s.execute(
                update(JobConfiguration)
                .where(JobConfiguration.job_key == FULL_VACUUM_JOB)
                .values(next_run_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            await s.commit()
        await service._process_due_jobs()
        await asyncio.gather(*service._dispatched)

    _, (run, *_) = await service.get_job_history(FULL_VACUUM_JOB)
    assert run.output is not None
    assert vacuums == [("agents", True)]
    assert run.output["vacuumed"] == "none"
    assert run.output["errors"] == ["vacuum:agents:TimeoutError"]
    assert run.output["skipped"].startswith("turned itself off: agents")
    assert (await _job(worker_db, FULL_VACUUM_JOB)).enabled is False


@pytest.mark.parametrize("cancels", [1, 2])
async def test_a_count_cancelled_leaves_none_going_on(
    worker_db: Maker, cancels: int
) -> None:
    """It has no time limit, so one nobody told would go on, holding its table."""
    running = text(
        "SELECT count(*) FROM pg_stat_activity WHERE state = 'active' AND "
        "query LIKE 'SELECT count(*)%FROM agents%' AND pid <> pg_backend_pid() "
        "AND datname = current_database()"
    )
    async with worker_db() as holder, worker_db() as watcher:
        await holder.execute(text("LOCK TABLE agents IN ACCESS EXCLUSIVE MODE"))
        count = asyncio.create_task(DatabaseMaintenanceCRUD.row_count("agents"))
        async with asyncio.timeout(10):
            while not await watcher.scalar(running):
                await watcher.rollback()
                await asyncio.sleep(0.05)

        for _ in range(cancels):
            count.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await count

        await asyncio.sleep(0.5)
        await watcher.rollback()
        assert await watcher.scalar(running) == 0
        await holder.rollback()


@pytest_asyncio.fixture
async def slow_rewrite(worker_db: Maker) -> AsyncIterator[Maker]:
    """`agents` takes 8 seconds to rewrite: one index of it is slow to build."""
    body = (
        "CREATE OR REPLACE FUNCTION slow_index(t text) RETURNS text LANGUAGE plpgsql "
        "IMMUTABLE AS $$ BEGIN PERFORM pg_sleep({}); RETURN t; END $$"
    )
    async with worker_db() as s:
        await s.execute(text(body.format(0)))
        await s.execute(
            text("CREATE INDEX slow_idx ON agents (slow_index(agent_name))")
        )
        s.add(make_agent(agent_name="a1"))
        await s.commit()
        await s.execute(text(body.format(8)))
        await s.commit()
    yield worker_db
    async with worker_db() as s:
        await s.execute(text("SET LOCAL statement_timeout = 0"))
        await s.execute(text("DROP INDEX slow_idx"))
        await s.execute(text("DROP FUNCTION slow_index(text)"))
        await s.commit()


async def _rewrites(maker: Maker) -> int:
    async with maker() as s:
        running = await s.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE state = 'active' "
                "AND query LIKE 'VACUUM FULL%' AND datname = current_database()"
            )
        )
        return running or 0


async def test_a_rewrite_cancelled_twice_leaves_its_table_free(
    slow_rewrite: Maker,
) -> None:
    """A stop cancels a run by hand with its request, then with the scheduler."""
    run = asyncio.create_task(DatabaseMaintenanceCRUD.vacuum("agents", full=True))
    async with asyncio.timeout(10):
        while not await _rewrites(slow_rewrite):
            await asyncio.sleep(0.05)

    run.cancel()
    await asyncio.sleep(0)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    await asyncio.sleep(0.5)
    assert await _rewrites(slow_rewrite) == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("hour", "start", "hours", "inside"),
    [
        (2, 2, 2, True),
        (3, 2, 2, True),
        (4, 2, 2, False),
        (1, 2, 2, False),
        (0, 23, 2, True),
        (1, 23, 2, False),
        (12, 5, 24, True),
    ],
)
def test_the_hours_end_before_their_last_and_cross_midnight(
    hour: int, start: int, hours: int, inside: bool
) -> None:
    assert in_hours(datetime(2026, 1, 5, hour, 59, tzinfo=UTC), start, hours) is inside


async def test_the_hours_are_the_default_timezones(worker_db: Maker) -> None:
    await _seed(worker_db, on=True, start_hour=2, hours=2)
    async with worker_session() as db:
        await SettingsCoreService.set_setting(
            db, "general.timezone", "America/New_York"
        )
    held = DatabaseMaintenanceCoreService._full_vacuum_held

    # Two in the morning in New York, winter and summer.
    assert await held(datetime(2026, 1, 5, 7, 30, tzinfo=UTC)) is None
    assert await held(datetime(2026, 7, 5, 6, 30, tzinfo=UTC)) is None
    assert await held(datetime(2026, 1, 5, 2, 30, tzinfo=UTC)) == (
        "outside its hours (02:00-04:00 America/New_York)"
    )


async def test_a_full_vacuum_gives_up_on_a_table_in_use(worker_db: Maker) -> None:
    """Whoever comes to the table while it waits for its lock waits behind it."""
    async with worker_db() as reader:
        await reader.execute(text("SELECT count(*) FROM jobs"))
        result = await DatabaseMaintenanceCoreService.vacuum("jobs", full=True)
        await reader.rollback()

    assert result.error is not None
    # Before a request that waits behind it is cut off.
    assert result.duration_seconds < 4.5
    again = await DatabaseMaintenanceCoreService.vacuum("jobs", full=True)
    assert again.error is None
    async with worker_db() as db:
        assert await db.scalar(text("SHOW lock_timeout")) == "0"


async def _job(maker: Maker, key: str) -> JobConfiguration:
    async with maker() as s:
        return (
            await s.scalars(
                select(JobConfiguration).where(JobConfiguration.job_key == key)
            )
        ).one()


async def test_an_upgraded_install_gets_the_cycle_on_and_full_vacuum_off(
    worker_db: Maker,
) -> None:
    async with worker_session() as db:
        await init_scheduler_defaults(db)
    async with worker_db() as s:
        await s.execute(
            delete(JobConfiguration).where(
                JobConfiguration.job_key.in_([CYCLE_JOB, FULL_VACUUM_JOB])
            )
        )
        await s.commit()

    async with worker_session() as db:
        await init_scheduler_defaults(db)

    cycle, full = (
        await _job(worker_db, CYCLE_JOB),
        await _job(worker_db, FULL_VACUUM_JOB),
    )
    hours = settings.server.database_maintenance_interval_hours
    assert (cycle.enabled, cycle.interval_seconds) == (True, hours * 3600)
    assert cycle.next_run_at is not None
    assert (full.enabled, full.next_run_at) == (False, None)


async def test_a_restart_leaves_the_cycles_next_run_where_it_was(
    worker_db: Maker,
) -> None:
    """So a server restarted more often than the interval still runs it."""
    due = datetime.now(UTC) + timedelta(minutes=7)
    async with worker_session() as db:
        await init_scheduler_defaults(db)
    async with worker_db() as s:
        await s.execute(
            update(JobConfiguration)
            .where(JobConfiguration.job_key == CYCLE_JOB)
            .values(next_run_at=due, enabled=False)
        )
        await s.commit()

    async with worker_session() as db:
        await init_scheduler_defaults(db)

    stored = await _job(worker_db, CYCLE_JOB)
    assert stored.next_run_at == due
    assert stored.enabled is False


async def test_a_start_gives_the_cycle_the_configured_interval(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with worker_session() as db:
        await init_scheduler_defaults(db)
    async with worker_db() as s:
        await s.execute(
            update(JobConfiguration)
            .where(JobConfiguration.job_key == CYCLE_JOB)
            .values(next_run_at=datetime.now(UTC) + timedelta(hours=20))
        )
        await s.commit()
    monkeypatch.setattr(settings_core_service, "MAINTENANCE_INTERVAL_SECONDS", 6 * 3600)

    async with worker_session() as db:
        await init_scheduler_defaults(db)
        await SettingsCoreService.apply_maintenance_interval(db)

    stored = await _job(worker_db, CYCLE_JOB)
    assert stored.interval_seconds == 6 * 3600
    assert stored.next_run_at is not None
    assert stored.next_run_at <= datetime.now(UTC) + timedelta(hours=6)


async def test_the_history_shows_what_went_wrong(
    worker_db: Maker, vacuums: Vacuums, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(table: str, *, full: bool) -> tuple[int, int]:
        raise RuntimeError("no")

    monkeypatch.setattr(DatabaseMaintenanceCRUD, "vacuum", staticmethod(refused))
    await _seed(worker_db, on=False)
    output = await _by_hand(CYCLE_JOB)
    assert "vacuum:jobs:RuntimeError" in output["errors"]
    async with worker_db() as s:
        run = (await s.scalars(select(JobExecution))).one()
        assert run.status == SchedulerExecutionStatus.WARNING
        user = make_user(role="admin")
        s.add(user)
        await s.flush()
        _, token = await AuthCoreService().create_session(s, user.id)
        await s.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        client.cookies.set(settings.security.session_cookie_name, token)
        panel = await client.get(f"/scheduler/jobs/{CYCLE_JOB}/history")

    assert "vacuum:jobs:RuntimeError" in panel.text
    assert "vacuumed: none" in panel.text
