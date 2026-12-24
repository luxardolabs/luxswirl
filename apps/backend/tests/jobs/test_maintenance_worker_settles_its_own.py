"""With two server processes on one database, a maintenance worker that lost the
database settles the job it claimed itself, never one the other process runs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.background import maintenance_worker
from app.core.datetime_utils import utc_now
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

QUEUED, RUNNING = MaintenanceJobStatus.QUEUED, MaintenanceJobStatus.RUNNING

# The worker's sessions from its start, with a job queued: the start's own, then the
# job's claim, its handler's and its outcome's.
CLAIM, OUTCOME = 2, 4


class Worker:
    """This process's worker, its handler and the session of it that breaks."""

    def __init__(self) -> None:
        self.ran: list[UUID] = []
        self.meanwhile: Callable[[], Awaitable[object]] | None = None
        self.opened = 0
        self.breaks: dict[int, str] = {}
        self.broke = asyncio.Event()

    async def handle(self, db: AsyncSession, job: MaintenanceJob) -> None:
        self.ran.append(job.id)
        if self.meanwhile is not None:
            await self.meanwhile()
            self.meanwhile = None

    def lost(self) -> OperationalError:
        self.broke.set()
        return OperationalError("connect", {}, ConnectionResetError(104, "reset"))


@pytest_asyncio.fixture
async def worker(worker_db, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Worker]:
    it = Worker()
    real = maintenance_worker.worker_session

    @asynccontextmanager
    async def session() -> AsyncIterator[AsyncSession]:
        it.opened += 1
        how = it.breaks.pop(it.opened, None)
        if how == "before":
            raise it.lost()
        async with real() as s:
            yield s
            if how == "rollback":
                raise it.lost()
        if how == "committed":
            raise it.lost()

    monkeypatch.setattr(maintenance_worker, "worker_session", session)
    monkeypatch.setitem(
        maintenance_worker.HANDLERS, MaintenanceJobKind.AGENT_DELETE, it.handle
    )
    yield it
    await maintenance_worker.stop_maintenance_worker()


async def _add(maker, status: MaintenanceJobStatus) -> UUID:
    async with maker() as s:
        job = MaintenanceJob(
            id=uuid4(),
            kind=MaintenanceJobKind.AGENT_DELETE,
            target_id=uuid4(),
            params={},
            status=status,
            started_at=utc_now() if status == RUNNING else None,
        )
        s.add(job)
        await s.commit()
        job_id: UUID = job.id
        return job_id


async def _status(maker, job_id: UUID) -> str:
    async with maker() as s:
        job = await s.get(MaintenanceJob, job_id)
        assert job is not None
        return str(job.status)


async def _run_one_more(maker) -> None:
    """A job queued now, run: whatever the worker had to settle, it has."""
    job_id = await _add(maker, QUEUED)
    async with asyncio.timeout(30):
        while await _status(maker, job_id) != "done":
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("breaks", [False, True], ids=["control", "one-error"])
async def test_an_idle_workers_lost_claim_fails_no_other_job(
    worker_db, worker: Worker, breaks: bool
) -> None:
    await maintenance_worker.start_maintenance_worker()
    theirs = await _add(worker_db, RUNNING)
    if breaks:
        # The next may be its hourly cleanup's; the one after is then a claim's.
        for nth in (1, 2):
            worker.breaks[worker.opened + nth] = "before"
        async with asyncio.timeout(30):
            while worker.breaks:
                await asyncio.sleep(0.05)
    await _run_one_more(worker_db)
    assert worker.broke.is_set() is breaks
    assert await _status(worker_db, theirs) == "running"


async def test_its_own_lost_outcome_is_failed_and_the_other_job_is_not(
    worker_db, worker: Worker
) -> None:
    mine = await _add(worker_db, QUEUED)
    theirs: list[UUID] = []

    async def they_claim() -> None:
        theirs.append(await _add(worker_db, RUNNING))

    worker.meanwhile = they_claim
    worker.breaks[OUTCOME] = "before"
    await maintenance_worker.start_maintenance_worker()
    await asyncio.wait_for(worker.broke.wait(), 30)
    await _run_one_more(worker_db)
    assert worker.ran[0] == mine
    assert await _status(worker_db, mine) == "failed"
    assert await _status(worker_db, theirs[0]) == "running"


async def test_a_claim_committed_with_its_answer_lost_is_failed(
    worker_db, worker: Worker
) -> None:
    mine = await _add(worker_db, QUEUED)
    worker.breaks[CLAIM] = "committed"
    await maintenance_worker.start_maintenance_worker()
    await asyncio.wait_for(worker.broke.wait(), 30)
    await _run_one_more(worker_db)
    assert mine not in worker.ran
    assert await _status(worker_db, mine) == "failed"


async def test_a_claim_rolled_back_leaves_the_job_to_who_claims_it_next(
    worker_db, worker: Worker
) -> None:
    mine = await _add(worker_db, QUEUED)
    worker.breaks[CLAIM] = "rollback"
    await maintenance_worker.start_maintenance_worker()
    await asyncio.wait_for(worker.broke.wait(), 30)
    async with worker_db() as s:
        await s.execute(
            update(MaintenanceJob)
            .where(MaintenanceJob.id == mine)
            .values(status=RUNNING, started_at=utc_now())
        )
        await s.commit()
    await _run_one_more(worker_db)
    assert mine not in worker.ran
    assert await _status(worker_db, mine) == "running"
