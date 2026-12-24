"""A cancel or a delete landing as a heartbeat dispatches the job holds: the
dispatch assigns only rows still pending, and never waits for one."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.services.core.job_core_service import JobCoreService
from fixtures.factories import make_agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

Change = Callable[[AsyncSession, UUID], Awaitable[object]]


async def _seed(maker: Any, *priorities: int) -> tuple[UUID, list[UUID]]:
    async with maker() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        jobs = [
            Job(
                job_type=JobType.NETWORK_SCAN,
                agent_id=agent.id,
                params={"subnet": "10.0.0.0/30"},
                priority=priority,
            )
            for priority in priorities
        ]
        s.add_all(jobs)
        await s.commit()
        return agent.id, [job.id for job in jobs]


@pytest.mark.parametrize(
    "change", [JobCoreService.cancel_job, JobCoreService.delete_job]
)
async def test_a_job_changed_beside_its_dispatch_is_left_out(
    worker_db: Any, change: Change
) -> None:
    agent_id, (changed, other) = await _seed(worker_db, 90, 10)

    async with worker_db() as operator, worker_db() as heartbeat:
        await change(operator, changed)
        await operator.flush()  # the row is held, the change not yet committed
        dispatched = await JobCoreService.get_jobs_for_dispatch(heartbeat, agent_id)
        await operator.commit()
        await heartbeat.commit()

    assert [job["job_id"] for job in dispatched] == [other]
    async with worker_db() as s:
        rows = (await s.execute(select(Job.id, Job.status))).all()
    stored = {row.id: row.status for row in rows}
    assert stored.get(changed) in (JobStatus.CANCELLED, None)
    assert stored[other] == JobStatus.ASSIGNED


async def test_a_dispatch_takes_the_highest_priority_first_up_to_its_limit(
    worker_db: Any,
) -> None:
    agent_id, ids = await _seed(worker_db, 10, 90, 50)

    async with worker_db() as s:
        jobs = await JobCoreService.get_pending_jobs_for_agent(s, agent_id, limit=2)
        await s.commit()

    assert [job.id for job in jobs] == [ids[1], ids[2]]
    assert all(job.status == JobStatus.ASSIGNED and job.assigned_at for job in jobs)
