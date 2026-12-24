"""A scan host no check can be made for is counted and named, and the checks of
the others are made; a setting every check shares still refuses the request."""

from __future__ import annotations

from typing import Any

import pytest
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType, ScanCheckKind
from app.models.job_model import Job
from app.schemas.admin_job_schema import AdminJobChecks
from app.services.core.admin_job_core_service import AdminJobCoreService
from app.services.core.job_to_check_core_service import (
    BulkCheckParams,
    JobToCheckCoreService,
)
from fixtures.factories import make_agent
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

GOOD = {"ip": "192.168.7.10", "hostname": None, "open_ports": [80]}
METADATA = {"ip": "169.254.169.254", "hostname": None, "open_ports": [80]}
LONG_NAME = {
    "ip": "192.168.7.12",
    "hostname": ".".join(["a" * 63] * 3 + ["b" * 61]),
    "open_ports": [80],
}


async def _scan(db: AsyncSession, *hosts: dict[str, Any]) -> Job:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    job = Job(
        job_type=JobType.NETWORK_SCAN,
        agent_id=agent.id,
        params={},
        status=JobStatus.COMPLETED,
        result={"discovered_hosts": list(hosts)},
    )
    db.add(job)
    await db.flush()
    return job


@pytest.mark.parametrize(
    ("host", "named", "why"),
    [
        (METADATA, "169.254.169.254", "blocked"),
        (LONG_NAME, "aaaa", "255"),
    ],
    ids=["metadata address", "longest name"],
)
async def test_the_other_hosts_get_their_checks(
    db: AsyncSession, host: dict[str, Any], named: str, why: str
) -> None:
    job = await _scan(db, host, GOOD)
    assert job.agent_id is not None

    made = await AdminJobCoreService.create_checks(
        db, job.id, AdminJobChecks(kind=ScanCheckKind.WEB, agent_id=job.agent_id)
    )

    targets = await db.scalars(select(Check.target))
    assert targets.all() == ["http://192.168.7.10:80"]
    assert (made.created, made.skipped, made.refused) == (1, 0, 1)
    assert len(made.errors) == 1
    assert named in made.errors[0] and why in made.errors[0]


async def test_a_setting_every_check_shares_refuses_the_request(
    db: AsyncSession,
) -> None:
    job = await _scan(db, GOOD)
    assert job.agent_id is not None

    with pytest.raises(ValidationError):
        await JobToCheckCoreService.create_ping_checks_from_job(
            db,
            job.id,
            BulkCheckParams(
                interval=-1, timeout=5, retry_attempts=1, agent_id=job.agent_id, tags=[]
            ),
        )


async def test_the_named_hosts_are_the_first_few(db: AsyncSession) -> None:
    job = await _scan(
        db, *({**METADATA, "ip": f"169.254.1.{n}"} for n in range(1, 31)), GOOD
    )
    assert job.agent_id is not None

    made = await AdminJobCoreService.create_checks(
        db, job.id, AdminJobChecks(kind=ScanCheckKind.PING, agent_id=job.agent_id)
    )

    assert (made.created, made.refused, len(made.errors)) == (1, 30, 10)
