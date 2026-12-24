"""A maintenance job whose outcome could not be written, because the database was down
as it ended, is failed once the database answers: it does not stay running."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from app.background import maintenance_worker
from app.core.datetime_utils import utc_now
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _status(maker, job_id: UUID) -> tuple[str, str | None]:
    async with maker() as s:
        job = await s.get(MaintenanceJob, job_id)
        assert job is not None
        return str(job.status), job.error


@pytest.mark.parametrize("handler_fails", [False, True], ids=["succeeded", "failed"])
@pytest.mark.parametrize("refused_sessions", [0, 1, 2])
async def test_it_is_failed_and_the_queue_goes_on(
    worker_db,
    monkeypatch: pytest.MonkeyPatch,
    handler_fails: bool,
    refused_sessions: int,
) -> None:
    first, second = uuid4(), uuid4()
    async with worker_db() as s:
        for job_id, age in ((first, 5), (second, 1)):
            s.add(
                MaintenanceJob(
                    id=job_id,
                    kind=MaintenanceJobKind.AGENT_DELETE,
                    target_id=uuid4(),
                    params={},
                    status=MaintenanceJobStatus.QUEUED,
                    created_at=utc_now() - timedelta(minutes=age),
                )
            )
        await s.commit()

    refusals = 0
    real = maintenance_worker.worker_session

    @asynccontextmanager
    async def session() -> AsyncIterator[AsyncSession]:
        nonlocal refusals
        if refusals:
            refusals -= 1
            raise OperationalError("connect", {}, ConnectionRefusedError(111, "down"))
        async with real() as s:
            yield s

    async def handler(db: AsyncSession, job: MaintenanceJob) -> None:
        nonlocal refusals
        if job.id == first:
            refusals = refused_sessions
            if handler_fails:
                raise RuntimeError("the connection was reset")

    monkeypatch.setattr(maintenance_worker, "worker_session", session)
    monkeypatch.setattr(maintenance_worker, "_POLL_IDLE_SECONDS", 0.02)
    monkeypatch.setattr(maintenance_worker, "_POLL_ERROR_BACKOFF_SECONDS", 0.02)
    monkeypatch.setitem(
        maintenance_worker.HANDLERS, MaintenanceJobKind.AGENT_DELETE, handler
    )
    loop = asyncio.create_task(maintenance_worker._maintenance_worker_loop())
    try:
        async with asyncio.timeout(20):
            while (await _status(worker_db, second))[0] != "done":
                await asyncio.sleep(0.05)
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)

    status, error = await _status(worker_db, first)
    if refused_sessions:
        assert status == "failed"
        assert "may have finished" in (error or "")
    else:  # control: the outcome was written
        assert status == ("failed" if handler_fails else "done")
