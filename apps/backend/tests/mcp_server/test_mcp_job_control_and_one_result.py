"""Cancelling and deleting an agent job, and reading one result whole, over MCP."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from fixtures.factories import (
    make_agent,
    make_check,
    make_check_result,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _job(db: AsyncSession, status: JobStatus) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    job = Job(
        job_type=JobType.NETWORK_SCAN,
        agent_id=agent.id,
        params={"subnet": "10.1.0.0/24"},
        status=status,
    )
    db.add(job)
    await db.flush()
    return job.id


async def _status(db: AsyncSession, job_id: UUID) -> JobStatus | None:
    return await db.scalar(select(Job.status).where(Job.id == job_id))


async def test_cancel_job_stops_an_unfinished_job_and_refuses_a_finished_one(
    db: AsyncSession,
) -> None:
    waiting = await _job(db, JobStatus.PENDING)
    done = await _job(db, JobStatus.COMPLETED)
    token = (await make_mcp_token(db, "editor", ["jobs:write"]))[1]

    async with mcp_client(token) as mcp:
        cancelled = await mcp.call("cancel_job", {"job_id": str(waiting)})
        refused = await mcp.refused("cancel_job", {"job_id": str(done)})

    assert (cancelled["id"], cancelled["status"]) == (str(waiting), "cancelled")
    assert str(done) in refused
    assert await _status(db, done) == JobStatus.COMPLETED


async def test_a_history_since_a_time_fits_the_points_asked_for(
    db: AsyncSession,
) -> None:
    agent, check = await setup_agent_with_check(db)
    now = utc_now()
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=now - timedelta(minutes=minutes),
        )
        for minutes in range(120)
    )
    await db.flush()
    window = {
        "check_id": str(check.id),
        "since": (now - timedelta(minutes=59, seconds=30)).isoformat(),
    }
    token = (await make_mcp_token(db, "viewer", ["checks:read"]))[1]

    async with mcp_client(token) as mcp:
        history = await mcp.call("get_check_history", {**window, "max_points": 5})
        summary = await mcp.call("get_check_summary", window)
        too_few = await mcp.refused("get_check_history", {**window, "max_points": 1})

    assert 0 < len(history["points"]) <= 5
    assert history["bucket_seconds"] == 1800
    assert summary["total"] == 60
    assert "max_points" in too_few


async def test_delete_job_removes_the_job(db: AsyncSession) -> None:
    job_id = await _job(db, JobStatus.COMPLETED)
    token = (await make_mcp_token(db, "editor", ["jobs:write"]))[1]

    async with mcp_client(token) as mcp:
        deleted = await mcp.rpc(
            "tools/call", {"name": "delete_job", "arguments": {"job_id": str(job_id)}}
        )
        gone = await mcp.refused("delete_job", {"job_id": str(job_id)})

    assert deleted["isError"] is False
    assert await _status(db, job_id) is None
    assert "not found" in gone.lower()


@pytest.mark.parametrize(
    ("role", "body"), [("editor", '{"state":"degraded"}'), ("viewer", None)]
)
async def test_get_check_result_returns_the_response_body_to_an_editor(
    db: AsyncSession, role: str, body: str | None
) -> None:
    agent, check = await setup_agent_with_check(db)
    other = make_check(agent_id=agent.id)
    result = make_check_result(
        check_id=check.id,
        agent_id=agent.id,
        success=False,
        response_data='{"state":"degraded"}',
    )
    db.add_all([other, result])
    await db.flush()
    check_id, other_id, result_id = str(check.id), str(other.id), str(result.id)
    token = (await make_mcp_token(db, role, ["checks:read"]))[1]

    async with mcp_client(token) as mcp:
        read = await mcp.call(
            "get_check_result",
            {"check_id": check_id, "result_id": result_id},
        )
        elsewhere = await mcp.refused(
            "get_check_result",
            {"check_id": other_id, "result_id": result_id},
        )
        unknown = await mcp.refused(
            "get_check_result",
            {"check_id": check_id, "result_id": str(uuid4())},
        )

    assert read["id"] == result_id
    assert read["response_data"] == body
    assert read["artifacts"] == []
    assert "has no result" in elsewhere
    assert "has no result" in unknown
