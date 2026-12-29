"""The queue's stop at a job that does not decrypt holds for a second worker too.

A claim skips a row another session holds. While one server held the oldest job, about
to find that its params do not decrypt, another server's claim ran the job behind it.
Claims now wait for each other, and a cancel, which holds a row and no claim, does not
hold them up.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.crud.maintenance_job_crud import MaintenanceJobCRUD
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob

pytestmark = pytest.mark.integration


async def _queue(worker_db: Any) -> tuple[UUID, UUID]:
    """Two queued jobs, the older first."""
    ids = (uuid4(), uuid4())
    for job_id in ids:
        async with worker_db() as s:
            s.add(
                MaintenanceJob(
                    id=job_id,
                    kind=MaintenanceJobKind.STATUS_PAGE_DELETE,
                    target_id=uuid4(),
                    status=MaintenanceJobStatus.QUEUED,
                    params={},
                    created_at=utc_now(),
                )
            )
            await s.commit()
    return ids


async def test_a_second_worker_never_passes_the_job_the_first_is_claiming(
    worker_db: Any,
) -> None:
    head, _ = await _queue(worker_db)
    async with worker_db() as one, worker_db() as two:
        assert await MaintenanceJobCRUD.claim_next(one) == head
        second = asyncio.create_task(MaintenanceJobCRUD.claim_next(two))
        await asyncio.sleep(0.5)
        waited = not second.done()
        # The first found it unreadable: its claim is undone, the job still queued.
        await one.rollback()
        claimed = await asyncio.wait_for(second, 5)
        await two.rollback()

    assert (waited, claimed) == (True, head)


async def test_a_claim_that_lands_leaves_the_next_job_to_the_second_worker(
    worker_db: Any,
) -> None:
    head, behind = await _queue(worker_db)
    async with worker_db() as one, worker_db() as two:
        assert await MaintenanceJobCRUD.claim_next(one) == head
        second = asyncio.create_task(MaintenanceJobCRUD.claim_next(two))
        await MaintenanceJobCRUD.mark_running(one, head)
        await one.commit()
        claimed = await asyncio.wait_for(second, 5)
        await two.rollback()

    assert claimed == behind


async def test_a_cancel_in_flight_holds_up_no_claim(worker_db: Any) -> None:
    head, behind = await _queue(worker_db)
    async with worker_db() as canceller, worker_db() as worker:
        assert await MaintenanceJobCRUD.cancel_queued(canceller, head, "Cancelled")
        claimed = await asyncio.wait_for(MaintenanceJobCRUD.claim_next(worker), 5)
        await worker.rollback()
        await canceller.commit()

    assert claimed == behind
