"""An agent is given a job with the timeout its type is documented to have."""

import pytest
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.services.core.job_core_service import JOB_CLASSES, JobCoreService
from fixtures.factories import make_agent
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("job_type", list(JOB_CLASSES))
async def test_a_job_is_sent_with_its_types_timeout(
    db: AsyncSession, job_type: JobType
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    db.add(
        Job(agent_id=agent.id, job_type=job_type, status=JobStatus.PENDING, params={})
    )
    await db.flush()

    (sent,) = await JobCoreService.get_jobs_for_dispatch(db, agent.id)

    assert sent["timeout_seconds"] == JOB_CLASSES[job_type].default_timeout_seconds
