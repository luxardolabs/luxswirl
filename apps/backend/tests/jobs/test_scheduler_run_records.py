"""Every run of a scheduled job leaves its record, by the scheduler or by hand.

No session is open while a job runs: the database ends a transaction left idle for
30 seconds, and a job may take minutes. The run's row is committed before the job
starts and its outcome in a session of its own, with the count and the lease given
back, so what a run leaves is whole or, for a server that died, says it was cut off.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.exceptions import SchedulerJobNotFoundException
from app.db import worker_session
from app.main import app
from app.models.enum_model import (
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.scheduler_model import JobConfiguration, JobExecution
from app.schemas.scheduler_schema import SchedulerJobResponse
from app.services.core import scheduler_core_service
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.cleanup_core_service import cleanup_old_job_executions
from app.services.core.scheduler_core_service import SchedulerCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

type Maker = async_sessionmaker[AsyncSession]
type Job = Callable[..., Awaitable[Any]]
KEY = "recorded_job"
BY = pytest.mark.parametrize("by_hand", [False, True], ids=["scheduled", "by hand"])


async def _seed(maker: Maker, **overrides: Any) -> None:
    fields: dict[str, Any] = {
        "job_key": KEY,
        "function_name": KEY,
        "display_name": "Recorded",
        "category": SchedulerJobCategory.CLEANUP,
        "trigger_type": SchedulerTriggerType.INTERVAL,
        "interval_seconds": 3600,
        "enabled": True,
        "next_run_at": datetime.now(UTC) - timedelta(seconds=1),
        **overrides,
    }
    async with maker() as s:
        s.add(JobConfiguration(**fields))
        await s.commit()


def _service(job: Job) -> SchedulerCoreService:
    service = SchedulerCoreService()
    service.job_functions[KEY] = job  # type: ignore[assignment]
    return service


async def _run(service: SchedulerCoreService, by_hand: bool) -> None:
    if by_hand:
        await service.execute_job_synchronously(KEY)
        return
    await service._process_due_jobs()
    await asyncio.gather(*service._dispatched)


async def _job(maker: Maker) -> JobConfiguration:
    async with maker() as s:
        return (
            await s.scalars(
                select(JobConfiguration).where(JobConfiguration.job_key == KEY)
            )
        ).one()


async def _runs(maker: Maker) -> list[JobExecution]:
    async with maker() as s:
        return list(
            await s.scalars(select(JobExecution).order_by(JobExecution.started_at))
        )


@asynccontextmanager
async def _admin_client(maker: Maker) -> AsyncIterator[AsyncClient]:
    async with maker() as s:
        user = make_user(role="admin")
        s.add(user)
        await s.flush()
        _, token = await AuthCoreService().create_session(s, user.id)
        await s.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
        headers={"Origin": "https://test", "HX-Request": "true"},
    ) as client:
        client.cookies.set(settings.security.session_cookie_name, token)
        yield client


async def _end_idle_transactions(maker: Maker) -> int:
    """What `idle_in_transaction_session_timeout` does to a session held open."""
    async with maker() as s:
        ended = await s.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND state LIKE 'idle in transaction%'"
            )
        )
        return len(ended.all())


@BY
@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
async def test_a_run_longer_than_an_idle_transaction_may_last_is_recorded(
    worker_db: Maker, by_hand: bool, fails: bool
) -> None:
    await _seed(worker_db)
    seen: list[SchedulerExecutionStatus] = []

    async def job() -> dict[str, int]:
        seen.extend(run.status for run in await _runs(worker_db))
        await _end_idle_transactions(worker_db)
        if fails:
            raise RuntimeError("boom")
        return {"deleted": 1}

    await _run(_service(job), by_hand)

    assert seen == [SchedulerExecutionStatus.RUNNING]
    (run,) = await _runs(worker_db)
    stored = await _job(worker_db)
    assert run.completed_at is not None
    assert run.duration_seconds is not None and run.duration_seconds >= 0
    if fails:
        assert run.status == SchedulerExecutionStatus.FAILED
        assert run.error_message == "boom"
        assert stored.failed_runs == 1
    else:
        assert run.status == SchedulerExecutionStatus.SUCCESS
        assert run.output == {"deleted": 1}
        assert stored.total_runs == 1
    assert stored.lease_token is None
    assert stored.lease_expires_at is None


@BY
@pytest.mark.filterwarnings("ignore::sqlalchemy.exc.SAWarning")
@pytest.mark.parametrize(
    "output",
    [
        {"at": datetime.now(UTC)},
        {"name": "a\x00b"},
        {"name": "\\\x00"},
        {"name": "\ud800"},
        {"mean": float("nan")},
    ],
    ids=["not JSON", "NUL", "NUL after a backslash", "surrogate", "NaN"],
)
async def test_output_that_cannot_be_stored_is_a_recorded_failure(
    worker_db: Maker, by_hand: bool, output: dict[str, Any]
) -> None:
    await _seed(worker_db, backoff_seconds=60)

    async def job() -> dict[str, Any]:
        return output

    await _run(_service(job), by_hand)

    (run,) = await _runs(worker_db)
    stored = await _job(worker_db)
    assert run.status == SchedulerExecutionStatus.FAILED
    assert run.error_message and "UPDATE" not in run.error_message
    assert run.duration_seconds is not None
    assert (stored.total_runs, stored.failed_runs) == (0, 1)
    assert stored.lease_token is None
    if not by_hand:
        assert stored.retry_count == 1
        assert stored.next_run_at is not None
        assert stored.next_run_at > datetime.now(UTC)


async def test_output_that_only_reads_like_a_nul_is_kept(worker_db: Maker) -> None:
    await _seed(worker_db)

    async def job() -> dict[str, str]:
        return {"name": "a\\u0000b"}

    await _run(_service(job), by_hand=True)

    (run,) = await _runs(worker_db)
    assert run.output == {"name": "a\\u0000b"}


@BY
async def test_a_success_the_database_could_not_take_at_once_is_a_success(
    worker_db: Maker, by_hand: bool
) -> None:
    """The job's row is held past the 5 s a statement may take."""
    await _seed(worker_db)
    locked = asyncio.Event()
    holders: list[asyncio.Task[None]] = []

    async def hold() -> None:
        async with worker_db() as s:
            await s.execute(select(JobConfiguration).with_for_update())
            locked.set()
            await asyncio.sleep(5.6)
            await s.rollback()

    async def job() -> dict[str, int]:
        holders.append(asyncio.create_task(hold()))
        await locked.wait()
        return {"deleted": 1}

    await _run(_service(job), by_hand)
    await asyncio.gather(*holders)

    (run,) = await _runs(worker_db)
    stored = await _job(worker_db)
    assert (run.status, run.output) == (
        SchedulerExecutionStatus.SUCCESS,
        {"deleted": 1},
    )
    assert (stored.total_runs, stored.failed_runs) == (1, 0)
    assert stored.lease_token is None


async def test_an_outcome_whose_first_record_was_not_confirmed_counts_once(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit landed and its answer was lost, so the record is tried again."""
    await _seed(worker_db)
    monkeypatch.setattr(scheduler_core_service, "RECORD_RETRY_DELAYS", (0.0,))

    async def job() -> dict[str, int]:
        return {"deleted": 1}

    service = _service(job)
    record = service._record
    tries = 0

    async def answer_lost(*args: Any) -> Any:
        nonlocal tries
        tries += 1
        answer = await record(*args)
        if tries == 1:
            raise ConnectionError("lost")
        return answer

    monkeypatch.setattr(service, "_record", answer_lost)

    out = await service.execute_job_synchronously(KEY)

    assert tries == 2
    assert out.status == SchedulerExecutionStatus.SUCCESS
    stored = await _job(worker_db)
    assert (stored.total_runs, stored.lease_token) == (1, None)


@pytest.mark.parametrize(
    ("interval", "ahead"),
    [(3600, 300), (60, 3600)],
    ids=["due in five minutes", "backed off an hour"],
)
async def test_a_run_by_hand_leaves_the_next_within_one_interval(
    worker_db: Maker, interval: int, ahead: int
) -> None:
    due = datetime.now(UTC) + timedelta(seconds=ahead)
    await _seed(worker_db, interval_seconds=interval, next_run_at=due, retry_count=8)

    async def job() -> dict[str, int]:
        return {}

    for _ in range(3):
        await _service(job).execute_job_synchronously(KEY)

    stored = await _job(worker_db)
    assert stored.next_run_at is not None
    left = stored.next_run_at - datetime.now(UTC)
    assert left <= timedelta(seconds=interval)
    # Still one of the slots the job had.
    assert (due - stored.next_run_at) % timedelta(seconds=interval) == timedelta(0)


async def test_turning_a_job_off_and_on_does_not_put_its_next_run_off(
    worker_db: Maker,
) -> None:
    due = datetime.now(UTC) + timedelta(minutes=55)
    await _seed(worker_db, next_run_at=due)
    service = SchedulerCoreService()

    for _ in range(3):
        async with worker_session() as db:
            await service.set_job_enabled(db, KEY, False)
        async with worker_session() as db:
            await service.toggle_job(db, KEY)

    assert (await _job(worker_db)).next_run_at == due


@BY
async def test_an_error_holding_a_nul_is_recorded(
    worker_db: Maker, by_hand: bool
) -> None:
    await _seed(worker_db)

    async def job() -> None:
        raise RuntimeError("bad \x00 byte")

    await _run(_service(job), by_hand)

    (run,) = await _runs(worker_db)
    assert run.error_message == "bad ? byte"


async def test_a_run_by_hand_answers_with_the_lease_given_back(
    worker_db: Maker,
) -> None:
    await _seed(worker_db)

    async def job() -> dict[str, int]:
        return {}

    async def bad_job() -> dict[str, int]:
        raise RuntimeError("boom")

    for function in (job, bad_job):
        out = await _service(function).execute_job_synchronously(KEY)

        assert out.job.lease_token is None
        assert out.job.lease_expires_at is None


@BY
async def test_a_run_whose_job_was_deleted_meanwhile_keeps_its_record(
    worker_db: Maker, by_hand: bool
) -> None:
    await _seed(worker_db)

    async def job() -> dict[str, int]:
        async with worker_db() as s:
            await s.execute(delete(JobConfiguration))
            await s.commit()
        return {"deleted": 1}

    if by_hand:
        with pytest.raises(SchedulerJobNotFoundException):
            await _run(_service(job), by_hand)
    else:
        await _run(_service(job), by_hand)

    (run,) = await _runs(worker_db)
    assert run.status == SchedulerExecutionStatus.SUCCESS
    assert run.output == {"deleted": 1}


async def _reset() -> SchedulerJobResponse:
    async with worker_session() as db:
        return await SchedulerCoreService().reset_job(db, KEY)


async def test_a_reset_during_a_failing_runs_disable_leaves_the_job_on(
    worker_db: Maker,
) -> None:
    """The reset comes while the run that turns the job off has yet to commit."""
    await _seed(worker_db, retry_count=4)
    async with worker_db() as failing:
        await failing.execute(
            update(JobConfiguration).values(enabled=False, retry_count=5)
        )
        reset = asyncio.create_task(_reset())
        await asyncio.sleep(0.5)
        assert not reset.done()
        await failing.commit()

    answered = await reset

    stored = await _job(worker_db)
    assert stored.enabled is answered.enabled is True
    assert stored.retry_count == answered.retry_count == 0
    assert stored.next_run_at is not None
    assert stored.next_run_at > datetime.now(UTC)


async def test_a_reset_of_a_job_that_is_on_leaves_its_next_run(
    worker_db: Maker,
) -> None:
    """Even one whose cron only an edit in SQL can have made."""
    due = datetime.now(UTC) + timedelta(minutes=5)
    await _seed(
        worker_db,
        trigger_type=SchedulerTriggerType.CRON,
        cron_expression="*/15 * * * *",
        retry_count=2,
        next_run_at=due,
    )

    answered = await _reset()

    assert (answered.retry_count, answered.next_run_at) == (0, due)


@pytest.mark.parametrize("retry_limit", [0, 100_000])
async def test_a_backoff_is_an_hour_at_most_whatever_the_retry_limit(
    worker_db: Maker, retry_limit: int
) -> None:
    await _seed(worker_db, retry_limit=retry_limit, retry_count=5_000)

    async def job() -> None:
        raise RuntimeError("boom")

    await _run(_service(job), by_hand=False)

    stored = await _job(worker_db)
    assert stored.enabled is True
    assert stored.retry_count == 5_001
    assert stored.next_run_at is not None
    assert stored.next_run_at <= datetime.now(UTC) + timedelta(hours=1)
    assert stored.lease_token is None


async def _cut_off_run(maker: Maker, lease_expires_at: datetime) -> UUID:
    """A run in flight in a server that died: its row, and the lease it held."""
    run_id = uuid4()
    async with maker() as s:
        await s.execute(
            update(JobConfiguration).values(
                lease_token=uuid4(), lease_expires_at=lease_expires_at
            )
        )
        s.add(
            JobExecution(
                id=run_id,
                job_key=KEY,
                job_name="Recorded",
                started_at=datetime.now(UTC) - timedelta(minutes=20),
                status=SchedulerExecutionStatus.RUNNING,
            )
        )
        await s.commit()
    return run_id


@BY
async def test_a_run_its_server_never_ended_is_closed_once_its_lease_lapses(
    worker_db: Maker, by_hand: bool
) -> None:
    await _seed(worker_db)
    await _cut_off_run(worker_db, datetime.now(UTC) - timedelta(seconds=1))

    async def job() -> dict[str, int]:
        return {}

    await _run(_service(job), by_hand)

    dead, run = await _runs(worker_db)
    assert dead.status == SchedulerExecutionStatus.FAILED
    assert dead.error_message == "Cut off before its outcome was recorded"
    assert dead.duration_seconds is None
    assert run.status == SchedulerExecutionStatus.SUCCESS


async def test_a_job_that_is_off_has_its_dead_run_closed_too(worker_db: Maker) -> None:
    await _seed(worker_db, enabled=False)
    await _cut_off_run(worker_db, datetime.now(UTC) - timedelta(seconds=1))

    await SchedulerCoreService()._process_due_jobs()

    (dead,) = await _runs(worker_db)
    assert dead.status == SchedulerExecutionStatus.FAILED
    assert (await _job(worker_db)).lease_token is None


async def test_a_run_under_a_live_lease_is_left_alone(worker_db: Maker) -> None:
    await _seed(worker_db)
    await _cut_off_run(worker_db, datetime.now(UTC) + timedelta(minutes=5))

    await SchedulerCoreService()._process_due_jobs()

    (live,) = await _runs(worker_db)
    assert live.status == SchedulerExecutionStatus.RUNNING


async def test_a_dead_run_whose_lease_an_older_release_cleared_is_closed(
    worker_db: Maker,
) -> None:
    await _seed(worker_db, enabled=False)
    await _cut_off_run(worker_db, datetime.now(UTC) - timedelta(seconds=1))
    async with worker_db() as s:
        await s.execute(
            update(JobConfiguration).values(lease_token=None, lease_expires_at=None)
        )
        await s.commit()

    await SchedulerCoreService()._process_due_jobs()

    (dead,) = await _runs(worker_db)
    assert dead.status == SchedulerExecutionStatus.FAILED


async def test_the_history_cleanup_keeps_its_own_record(worker_db: Maker) -> None:
    await _seed(worker_db, parameters={"days_to_keep": 0})
    await _history(worker_db, KEY, 1.0)

    await _run(_service(cleanup_old_job_executions), by_hand=True)

    (run,) = await _runs(worker_db)
    assert run.output == {"deleted": 1, "days_to_keep": 0}


@pytest.mark.parametrize("ticks", [0, 1, 3, 10, 30])
async def test_a_stop_as_a_cut_off_run_gives_its_lease_back_waits_for_that(
    worker_db: Maker, ticks: int
) -> None:
    """The server's stop cancels the requests in flight, then the scheduler's runs:
    a run by hand is cancelled twice."""
    await _seed(worker_db)
    began = asyncio.Event()

    async def job() -> None:
        began.set()
        await asyncio.sleep(60)

    service = _service(job)
    request = asyncio.create_task(service.execute_job_synchronously(KEY))
    await asyncio.wait_for(began.wait(), 10)
    request.cancel()
    for _ in range(ticks):
        await asyncio.sleep(0)

    await service.stop()
    await asyncio.gather(request, return_exceptions=True)

    (run,) = await _runs(worker_db)
    assert run.status == SchedulerExecutionStatus.FAILED
    assert (await _job(worker_db)).lease_token is None


@BY
async def test_a_stop_says_the_run_was_cut_off(worker_db: Maker, by_hand: bool) -> None:
    await _seed(worker_db)
    began = asyncio.Event()

    async def job() -> None:
        began.set()
        await asyncio.sleep(60)

    service = _service(job)
    running = asyncio.create_task(_run(service, by_hand))
    await asyncio.wait_for(began.wait(), 10)

    await service.stop()
    await asyncio.gather(running, return_exceptions=True)

    (run,) = await _runs(worker_db)
    stored = await _job(worker_db)
    assert run.status == SchedulerExecutionStatus.FAILED
    assert run.error_message == "Cut off before its outcome was recorded"
    assert stored.lease_token is None
    assert (stored.failed_runs, stored.retry_count) == (0, 0)


async def _history(maker: Maker, key: str, *seconds: float | None) -> None:
    async with maker() as s:
        for duration in seconds:
            s.add(
                JobExecution(
                    id=uuid4(),
                    job_key=key,
                    job_name=key,
                    started_at=datetime.now(UTC),
                    status=SchedulerExecutionStatus.SUCCESS,
                    duration_seconds=duration,
                )
            )
        await s.commit()


async def test_every_answer_about_a_job_carries_the_mean_of_its_runs(
    worker_db: Maker,
) -> None:
    await _seed(worker_db, enabled=False)
    # A run in flight, or cut off, has no duration and counts for nothing.
    await _history(worker_db, KEY, 1.0, 2.0, 6.0, None)
    await _history(worker_db, "another_job", 100.0)
    service = SchedulerCoreService()

    (listed,) = await service.get_all_jobs()
    job, _ = await service.get_job_history(KEY)

    assert listed.average_duration == pytest.approx(3.0)
    assert job.average_duration == pytest.approx(3.0)
    assert (await service.get_job(KEY)).average_duration == pytest.approx(3.0)
    async with worker_session() as db:
        reset = await service.reset_job(db, KEY)
        toggled = await service.toggle_job(db, KEY)
        turned_on = await service.set_job_enabled(db, KEY, True)
    for answered in (reset, toggled, turned_on):
        assert answered.average_duration == pytest.approx(3.0)


async def test_a_run_by_hand_is_in_the_mean_it_answers(worker_db: Maker) -> None:
    await _seed(worker_db)

    async def job() -> dict[str, int]:
        return {}

    out = await _service(job).execute_job_synchronously(KEY)

    assert out.duration_seconds is not None
    assert out.job.average_duration == pytest.approx(out.duration_seconds)


async def test_a_job_that_never_ran_has_no_mean(worker_db: Maker) -> None:
    await _seed(worker_db)

    (job,) = await SchedulerCoreService().get_all_jobs()

    assert job.average_duration is None


async def test_the_page_shows_the_mean_and_the_time_to_the_next_run(
    worker_db: Maker,
) -> None:
    next_run_at = datetime.now(UTC) + timedelta(hours=3)
    await _seed(worker_db, next_run_at=next_run_at)
    await _seed(
        worker_db,
        job_key="never_ran",
        next_run_at=datetime.now(UTC) + timedelta(seconds=40),
    )
    await _history(worker_db, KEY, 1.0, 2.0, 6.0)
    async with _admin_client(worker_db) as client:
        page = (await client.get("/scheduler")).text

    rows = {
        key: " ".join(page.split(f'id="job-row-{key}"')[1].split("</tr>")[0].split())
        for key in (KEY, "never_ran")
    }
    assert "avg 3.0s" in rows[KEY]
    assert "> in 3 h <" in rows[KEY]
    assert "avg -" in rows["never_ran"]
    assert re.search(r"> in (40|39|38|37|36|35) s <", rows["never_ran"])
    assert "in the future" not in page


async def test_the_page_shows_a_job_whose_run_is_going_as_running(
    worker_db: Maker,
) -> None:
    now = datetime.now(UTC)
    await _seed(
        worker_db, lease_token=uuid4(), lease_expires_at=now + timedelta(minutes=5)
    )
    await _seed(
        worker_db, job_key="waiting", next_run_at=now + timedelta(hours=3, minutes=1)
    )
    async with _admin_client(worker_db) as client:
        page = (await client.get("/scheduler")).text

    rows = {
        key: page.split(f'id="job-row-{key}"')[1].split("</tr>")[0]
        for key in (KEY, "waiting")
    }
    assert "Running" in rows[KEY]
    assert "Running" not in rows["waiting"]
