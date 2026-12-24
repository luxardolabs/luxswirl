"""A stop ends the scheduler's jobs and gives back their leases, so a job cut off
by a restart runs again at once rather than when its lease lapses."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from app.crud.scheduler_crud import JobConfigurationCRUD
from app.models.enum_model import SchedulerJobCategory, SchedulerTriggerType
from app.models.scheduler_model import JobConfiguration
from app.services.core import scheduler_core_service
from app.services.core.scheduler_core_service import SchedulerCoreService
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

type Maker = async_sessionmaker[AsyncSession]
KEY = "slow_job"


class _SlowJob:
    """A job that runs until it is cancelled, and past `ignored` cancels."""

    def __init__(self, ignored: int = 0) -> None:
        self.began, self.ended = asyncio.Event(), asyncio.Event()
        self.release = asyncio.Event()
        self._ignored = ignored

    async def __call__(self) -> dict[str, object]:
        self.began.set()
        try:
            for _ in range(self._ignored):
                with contextlib.suppress(asyncio.CancelledError):
                    await self.release.wait()
            await self.release.wait()
        finally:
            self.ended.set()
        return {}


async def _scheduler(maker: Maker, job: _SlowJob) -> SchedulerCoreService:
    """A scheduler with `job` due now."""
    async with maker() as db:
        db.add(
            JobConfiguration(
                job_key=KEY,
                function_name=KEY,
                display_name="Slow Job",
                category=SchedulerJobCategory.MONITORING,
                trigger_type=SchedulerTriggerType.INTERVAL,
                interval_seconds=60,
                enabled=True,
                next_run_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        await db.commit()
    scheduler = SchedulerCoreService()
    scheduler.job_functions[KEY] = job
    return scheduler


async def _leased(maker: Maker) -> bool:
    async with maker() as db:
        stored = await JobConfigurationCRUD.get_by_job_key(db, KEY)
        assert stored is not None
        return stored.lease_token is not None


async def test_a_stop_ends_a_running_job_and_the_next_start_runs_it(
    worker_db: Maker,
) -> None:
    job = _SlowJob()
    scheduler = await _scheduler(worker_db, job)
    await scheduler.start()
    await asyncio.wait_for(job.began.wait(), 10)
    assert await _leased(worker_db)

    await scheduler.stop()

    assert job.ended.is_set()
    assert not await _leased(worker_db)
    again = _SlowJob()
    restarted = SchedulerCoreService()
    restarted.job_functions[KEY] = again
    await restarted.start()
    await asyncio.wait_for(again.began.wait(), 10)
    await restarted.stop()


async def test_a_run_by_hand_cut_off_with_its_request_gives_its_lease_back(
    worker_db: Maker,
) -> None:
    job = _SlowJob()
    scheduler = await _scheduler(worker_db, job)

    # A request's task group cancels again at every await, its cleanup's too.
    async with anyio.create_task_group() as request:
        request.start_soon(scheduler.execute_job_synchronously, KEY)
        await asyncio.wait_for(job.began.wait(), 10)
        request.cancel_scope.cancel()

    assert job.ended.is_set()
    assert not await _leased(worker_db)


async def test_a_stop_ends_a_run_by_hand(worker_db: Maker) -> None:
    job = _SlowJob()
    scheduler = await _scheduler(worker_db, job)
    run = asyncio.create_task(scheduler.execute_job_synchronously(KEY))
    await asyncio.wait_for(job.began.wait(), 10)

    await scheduler.stop()

    assert job.ended.is_set()
    assert not await _leased(worker_db)
    with pytest.raises(asyncio.CancelledError):
        await run


async def test_a_job_that_outlasts_the_stop_keeps_its_lease(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Still running, so no other server may start it; the stop goes on."""
    monkeypatch.setattr(scheduler_core_service, "STOP_JOBS_SECONDS", 0.2)
    job = _SlowJob(ignored=1)
    scheduler = await _scheduler(worker_db, job)
    await scheduler.start()
    await asyncio.wait_for(job.began.wait(), 10)

    await asyncio.wait_for(scheduler.stop(), 5)

    assert not job.ended.is_set()
    assert await _leased(worker_db)
    job.release.set()
    async with asyncio.timeout(10):
        while await _leased(worker_db):
            await asyncio.sleep(0.05)


async def test_a_scheduler_that_does_not_end_does_not_hold_the_stop(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its look for due jobs goes on past the cancel, say in a driver's cleanup."""
    monkeypatch.setattr(scheduler_core_service, "STOP_JOBS_SECONDS", 0.2)
    looking, release = asyncio.Event(), asyncio.Event()

    async def due(*_: object) -> list[JobConfiguration]:
        looking.set()
        while not release.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release.wait()
        return []

    monkeypatch.setattr(JobConfigurationCRUD, "get_due_jobs", staticmethod(due))
    scheduler = SchedulerCoreService()
    before = asyncio.all_tasks()
    await scheduler.start()
    await asyncio.wait_for(looking.wait(), 10)
    loop = asyncio.all_tasks() - before

    stopping = asyncio.ensure_future(scheduler.stop())
    done, _ = await asyncio.wait({stopping}, timeout=3)
    release.set()
    await stopping
    for task in loop:
        task.cancel()
    await asyncio.gather(*loop, return_exceptions=True)

    assert done
