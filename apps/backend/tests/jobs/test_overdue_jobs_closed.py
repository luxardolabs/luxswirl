"""A job its agent never reports on does not stay open for ever: the job cleanup
fails it once no run of its type could still be going on."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.background.job_purge import purge_pass
from app.core.datetime_utils import utc_now
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.schemas.job_schema import JobResultSubmit
from app.services.core.job_core_service import JobCoreService
from fixtures.factories import make_agent
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LONG_AGO = timedelta(hours=2)


async def _agent(maker: Any) -> UUID:
    async with maker() as s:
        agent = make_agent()
        s.add(agent)
        await s.commit()
        return agent.id


async def _job(
    maker: Any,
    agent_id: UUID,
    status: JobStatus,
    ago: timedelta,
    job_type: JobType = JobType.NETWORK_SCAN,
) -> UUID:
    at = utc_now() - ago
    async with maker() as s:
        job = Job(
            job_type=job_type,
            agent_id=agent_id,
            params={},
            status=status,
            assigned_at=at,
            started_at=at if status == JobStatus.RUNNING else None,
        )
        s.add(job)
        await s.commit()
        return job.id


async def _stored(maker: Any, job_id: UUID) -> Job:
    async with maker() as s:
        job = await s.get(Job, job_id)
        assert job is not None
        return job


async def test_a_job_running_past_any_run_of_its_type_is_failed(worker_db: Any) -> None:
    agent_id = await _agent(worker_db)
    lost = await _job(worker_db, agent_id, JobStatus.RUNNING, LONG_AGO)

    await purge_pass()

    job = await _stored(worker_db, lost)
    assert job.status == JobStatus.FAILED
    assert job.error is not None and job.error.startswith("No result:")
    assert job.completed_at is not None


async def test_the_bound_is_the_job_types_own_and_leaves_a_margin(
    worker_db: Any,
) -> None:
    agent_id = await _agent(worker_db)
    ago = timedelta(minutes=35)  # over a discovery's bound, under a scan's
    scan = await _job(worker_db, agent_id, JobStatus.RUNNING, ago)
    discover = await _job(
        worker_db, agent_id, JobStatus.RUNNING, ago, JobType.NETWORK_DISCOVER
    )

    await purge_pass()

    assert (await _stored(worker_db, scan)).status == JobStatus.RUNNING
    assert (await _stored(worker_db, discover)).status == JobStatus.FAILED


async def test_an_assigned_job_is_failed_only_once_its_agent_works_on_nothing(
    worker_db: Any,
) -> None:
    idle, busy = await _agent(worker_db), await _agent(worker_db)
    lost = await _job(worker_db, idle, JobStatus.ASSIGNED, LONG_AGO)
    queued = await _job(worker_db, busy, JobStatus.ASSIGNED, LONG_AGO)
    await _job(worker_db, busy, JobStatus.RUNNING, timedelta(minutes=5))
    fresh = await _job(worker_db, idle, JobStatus.ASSIGNED, timedelta(minutes=5))

    await purge_pass()

    assert (await _stored(worker_db, lost)).status == JobStatus.FAILED
    assert (await _stored(worker_db, queued)).status == JobStatus.ASSIGNED
    assert (await _stored(worker_db, fresh)).status == JobStatus.ASSIGNED


async def test_a_result_after_the_close_changes_nothing(worker_db: Any) -> None:
    """As after a cancel: a finished job keeps its state, and the agent reads it."""
    agent_id = await _agent(worker_db)
    lost = await _job(worker_db, agent_id, JobStatus.RUNNING, LONG_AGO)
    await purge_pass()

    async with worker_db() as s:
        answered = await JobCoreService.submit_job_result(
            s, lost, JobResultSubmit(status=JobStatus.COMPLETED, result={})
        )
        await s.commit()

    assert answered is not None and answered.status == JobStatus.FAILED
    assert (await _stored(worker_db, lost)).result is None


async def test_a_result_landing_beside_the_cleanup_is_kept(worker_db: Any) -> None:
    agent_id = await _agent(worker_db)
    late = await _job(worker_db, agent_id, JobStatus.RUNNING, LONG_AGO)

    async def submit(s: AsyncSession) -> None:
        await JobCoreService.submit_job_result(
            s, late, JobResultSubmit(status=JobStatus.COMPLETED, result={})
        )

    async with worker_db() as s:
        await submit(s)  # its row is held while the cleanup runs
        await purge_pass()
        await s.commit()

    assert (await _stored(worker_db, late)).status == JobStatus.COMPLETED
