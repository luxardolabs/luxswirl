"""A stop ends every background worker while it waits on the database, and one that
does not end is left behind, so none of them holds the server past the ten seconds
Docker gives it. What the stop cut off is done after the next start."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from app.background import (
    alert_decision_worker,
    alerting_word_worker,
    alive_call_worker,
    database_maintenance,
    job_purge,
    maintenance_worker,
    notification_delivery_worker,
    session_cleanup,
    trusted_proxy_refresh,
)
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.crud.timescale_crud import TimescaleCRUD
from app.db.database import init_timescale
from app.models.enum_model import (
    MaintenanceJobKind,
    MaintenanceJobStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.maintenance_job_model import MaintenanceJob
from app.models.scheduler_model import JobConfiguration
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService,
)
from app.services.core.scheduler_core_service import (
    STOP_JOBS_SECONDS,
    SchedulerCoreService,
)
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.integration

# Under the five seconds the database gives a statement: past that, the statement's
# own end, not the stop, would have ended the worker.
PROMPT = 3.0

type Step = Callable[[], object]


@pytest_asyncio.fixture
async def outside(worker_db: object) -> AsyncIterator[AsyncEngine]:
    """The database as another client sees it, to hold locks and look on."""
    engine = create_async_engine(WORKER_DATABASE_URL)
    yield engine
    await engine.dispose()


@asynccontextmanager
async def _held(engine: AsyncEngine, table: str) -> AsyncIterator[None]:
    """`table` locked, so whoever reads it waits."""
    async with engine.connect() as holder:
        await holder.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
        try:
            yield
        finally:
            await holder.rollback()


async def _someone_waits(engine: AsyncEngine) -> None:
    async with asyncio.timeout(30), engine.connect() as c:
        while not await c.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND datname = current_database() AND pid <> pg_backend_pid()"
            )
        ):
            # A transaction keeps the first answer it got.
            await c.rollback()
            await asyncio.sleep(0.05)


async def _call(step: Step) -> None:
    """Some of these are coroutines; a start that is not returns its task, which
    is not waited for."""
    done = step()
    if inspect.iscoroutine(done):
        await done


async def _seconds_to_stop(stop: Step, before: set[asyncio.Task[object]]) -> float:
    """How long `stop` takes; everything started since `before` has ended."""
    began = time.monotonic()
    stopping = asyncio.ensure_future(_call(stop))
    try:
        done, _ = await asyncio.wait({stopping}, timeout=8)
        took = time.monotonic() - began
        assert done, "the stop waits on"
        assert asyncio.all_tasks() == before, "still running"
        return took
    finally:
        # A worker that swallows its cancel is asked again, or the test hangs.
        while left := asyncio.all_tasks() - before:
            for task in left - {stopping}:
                task.cancel()
            await asyncio.wait(left, timeout=0.5)


def _often(monkeypatch: pytest.MonkeyPatch) -> None:
    """The workers that wait their interval out first wait a moment."""
    monkeypatch.setattr(settings.server, "job_purge_interval_hours", 0.00001)
    monkeypatch.setattr(session_cleanup, "CLEANUP_INTERVAL_HOURS", 0.00001)
    monkeypatch.setattr(alive_call_worker, "LOOK_SECONDS", 0.01)
    monkeypatch.setattr(alerting_word_worker, "LOOK_SECONDS", 0.01)


@pytest.mark.parametrize(
    ("start", "stop", "table"),
    [
        pytest.param(
            alert_decision_worker.start_alert_decision_worker,
            alert_decision_worker.stop_alert_decision_worker,
            "alert_decision_queue",
            id="decisions",
        ),
        pytest.param(
            notification_delivery_worker.start_notification_delivery_worker,
            notification_delivery_worker.stop_notification_delivery_worker,
            "notification_logs",
            id="deliveries",
        ),
        pytest.param(
            alive_call_worker.start_alive_call_worker,
            alive_call_worker.stop_alive_call_worker,
            "outside_watches",
            id="alive-call",
        ),
        pytest.param(
            alerting_word_worker.start_alerting_word_worker,
            alerting_word_worker.stop_alerting_word_worker,
            "job_configurations",
            id="alerting-word",
        ),
        pytest.param(
            maintenance_worker.start_maintenance_worker,
            maintenance_worker.stop_maintenance_worker,
            "maintenance_jobs",
            id="maintenance-jobs",
        ),
        pytest.param(
            job_purge.start_job_purge_task,
            job_purge.stop_job_purge_task,
            "jobs",
            id="purge",
        ),
        pytest.param(
            session_cleanup.start_session_cleanup_task,
            session_cleanup.stop_session_cleanup_task,
            "sessions",
            id="sessions",
        ),
    ],
)
async def test_a_worker_waiting_on_the_database_ends_with_the_server(
    outside: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    start: Step,
    stop: Step,
    table: str,
) -> None:
    _often(monkeypatch)
    before = asyncio.all_tasks()
    await _call(start)
    async with _held(outside, table):
        await _someone_waits(outside)
        assert await _seconds_to_stop(stop, before) < PROMPT


async def test_the_scheduler_waiting_on_the_database_ends_with_the_server(
    outside: AsyncEngine,
) -> None:
    scheduler = SchedulerCoreService()
    before = asyncio.all_tasks()
    async with _held(outside, "job_configurations"):
        await scheduler.start()
        await _someone_waits(outside)
        assert await _seconds_to_stop(scheduler.stop, before) < PROMPT


async def test_a_job_cut_off_in_a_savepoint_is_not_taken_for_a_failed_entry(
    worker_db, outside: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler that goes on past a failed entry must not go on past the stop; the
    next start says the job was interrupted."""
    went_on = False

    async def handle(db: AsyncSession, job: MaintenanceJob) -> None:
        nonlocal went_on
        with contextlib.suppress(Exception):
            async with db.begin_nested():
                await db.execute(text("SELECT count(*) FROM agents"))
        went_on = True

    kind = MaintenanceJobKind.BULK_CHECK_DELETE
    monkeypatch.setitem(maintenance_worker.HANDLERS, kind, handle)
    async with worker_db() as db:
        job = MaintenanceJob(kind=kind, target_id=uuid4(), params={})
        db.add(job)
        await db.commit()
    before = asyncio.all_tasks()
    async with _held(outside, "agents"):
        await maintenance_worker.start_maintenance_worker()
        await _someone_waits(outside)
        took = await _seconds_to_stop(
            maintenance_worker.stop_maintenance_worker, before
        )
    assert took < PROMPT
    assert not went_on

    await maintenance_worker.start_maintenance_worker()
    await maintenance_worker.stop_maintenance_worker()
    async with worker_db() as db:
        stored = await db.get(MaintenanceJob, job.id)
        assert stored is not None
        assert stored.status == MaintenanceJobStatus.FAILED


@pytest.mark.parametrize(
    ("module", "start", "stop", "work"),
    [
        (
            alert_decision_worker,
            alert_decision_worker.start_alert_decision_worker,
            alert_decision_worker.stop_alert_decision_worker,
            "decide_queued_alerts",
        ),
        (
            maintenance_worker,
            maintenance_worker.start_maintenance_worker,
            maintenance_worker.stop_maintenance_worker,
            "process_next_job",
        ),
        (
            job_purge,
            job_purge.start_job_purge_task,
            job_purge.stop_job_purge_task,
            "purge_pass",
        ),
        (
            trusted_proxy_refresh,
            trusted_proxy_refresh.start_trusted_proxy_refresh_task,
            trusted_proxy_refresh.stop_trusted_proxy_refresh_task,
            "refresh_trusted_proxy_hosts",
        ),
    ],
    ids=["decisions", "maintenance-jobs", "purge", "proxies"],
)
async def test_a_worker_that_does_not_end_is_left_behind(
    worker_db,
    monkeypatch: pytest.MonkeyPatch,
    module: object,
    start: Step,
    stop: Step,
    work: str,
) -> None:
    """Whatever keeps it: here work that goes on past the cancel."""
    _often(monkeypatch)
    began, release = asyncio.Event(), asyncio.Event()

    async def stubborn(*_: object) -> int:
        began.set()
        while not release.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release.wait()
        raise asyncio.CancelledError

    monkeypatch.setattr(module, work, stubborn)
    before = asyncio.all_tasks()
    await _call(start)
    await asyncio.wait_for(began.wait(), 10)
    left = asyncio.all_tasks() - before
    stopping = asyncio.ensure_future(_call(stop))
    try:
        done, _ = await asyncio.wait({stopping}, timeout=PROMPT)
    finally:
        release.set()
        await stopping
        await asyncio.gather(*left, return_exceptions=True)
    assert done


# ── The aggregates' refresh and rebuild ─────────────────────────────────────


async def _an_hour_without_its_row(maker, engine: AsyncEngine) -> str:
    """Results whose hours the hourly aggregate lacks; the aggregate's table."""
    async with maker() as db:
        agent = make_agent()
        db.add(agent)
        await db.flush()
        check = make_check(agent_id=agent.id)
        db.add(check)
        await db.flush()
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                timestamp=utc_now() - timedelta(days=5),
                success=True,
            )
        )
        await db.commit()
        assert await TimescaleCRUD.has_timescaledb(db)
    async with engine.connect() as c:
        table: str = await c.scalar(
            text(
                "SELECT format('%I.%I', materialization_hypertable_schema, "
                "materialization_hypertable_name) "
                "FROM timescaledb_information.continuous_aggregates "
                "WHERE view_name = 'check_results_hourly'"
            )
        )
        return table


@pytest.mark.parametrize("cycle", [False, True], ids=["rebuild", "cycle"])
async def test_a_stop_ends_a_refresh_and_the_next_start_makes_it_good(
    worker_db, outside: AsyncEngine, cycle: bool
) -> None:
    await init_timescale(outside)
    table = await _an_hour_without_its_row(worker_db, outside)
    scheduler = SchedulerCoreService()
    if cycle:
        async with worker_db() as db:
            db.add(
                JobConfiguration(
                    job_key="database_maintenance",
                    function_name="run_database_maintenance",
                    display_name="Database Maintenance",
                    category=SchedulerJobCategory.SYSTEM,
                    trigger_type=SchedulerTriggerType.INTERVAL,
                    interval_seconds=86400,
                    max_runtime_seconds=7200,
                    enabled=True,
                    next_run_at=utc_now() - timedelta(minutes=1),
                )
            )
            await db.commit()
    before = asyncio.all_tasks()
    # What a refresh writes; a plain read of the aggregate goes on.
    async with outside.connect() as holder:
        await holder.execute(text(f"LOCK TABLE {table} IN EXCLUSIVE MODE"))
        stop: Step
        if cycle:
            await scheduler.start()
            stop = scheduler.stop
        else:
            database_maintenance.start_hourly_rebuild_task()
            stop = database_maintenance.stop_hourly_rebuild_task
        await _someone_waits(outside)
        took = await _seconds_to_stop(stop, before)
        await holder.rollback()
    assert took < (STOP_JOBS_SECONDS + PROMPT if cycle else PROMPT)

    assert await DatabaseMaintenanceCoreService.rebuild_hourly_gaps() == 1
    async with worker_db() as db:
        counted = await db.scalar(
            text("SELECT sum(check_count) FROM check_results_hourly")
        )
    assert counted == 1
