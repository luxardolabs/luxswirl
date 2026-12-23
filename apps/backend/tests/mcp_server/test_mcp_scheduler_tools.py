"""The scheduler tools, over the wire.

The scheduler commits through sessions of its own, so these run on really-committing
sessions (`worker_db`) and read what landed from a fresh one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from app.models.enum_model import (
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.mcp_tool_call_model import MCPToolCall
from app.models.scheduler_model import JobConfiguration, JobExecution
from app.services.core.scheduler_core_service import scheduler_service
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

JOB = "test_job"
type Maker = async_sessionmaker[AsyncSession]


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The parameters of each run of `test_job`, in order."""
    calls: list[dict[str, Any]] = []

    async def _noop(**kwargs: Any) -> dict[str, bool]:
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setitem(scheduler_service.job_functions, "test_noop", _noop)
    return calls


async def _seed(maker: Maker, **overrides: Any) -> str:
    """`test_job`, and an admin's token."""
    fields: dict[str, Any] = {
        "job_key": JOB,
        "function_name": "test_noop",
        "display_name": "Test Job",
        "category": SchedulerJobCategory.MONITORING,
        "trigger_type": SchedulerTriggerType.INTERVAL,
        "interval_seconds": 60,
        "enabled": True,
        **overrides,
    }
    async with maker() as s:
        s.add(JobConfiguration(**fields))
        _, token = await user_with_token(s, "admin", ["*"])
        await s.commit()
    return token


async def _job(maker: Maker) -> JobConfiguration:
    async with maker() as s:
        return (
            await s.scalars(
                select(JobConfiguration).where(JobConfiguration.job_key == JOB)
            )
        ).one()


async def test_jobs_and_their_history_are_read(worker_db: Maker) -> None:
    token = await _seed(worker_db)
    async with worker_db() as s:
        for minutes in (3, 2, 1):
            s.add(
                JobExecution(
                    id=uuid4(),
                    job_key=JOB,
                    job_name="Test Job",
                    category=SchedulerJobCategory.MONITORING,
                    started_at=datetime.now(UTC) - timedelta(minutes=minutes),
                    status=SchedulerExecutionStatus.SUCCESS,
                )
            )
        await s.commit()
    async with mcp_http() as http:
        caller = McpCaller(http, token)
        listed = await caller.ok("list_scheduler_jobs")
        one = await caller.ok("get_scheduler_job", job=JOB)
        history = await caller.ok("get_scheduler_job_history", job=JOB, limit=2)
        too_many = await caller.refused("get_scheduler_job_history", job=JOB, limit=201)

    assert JOB in {j["job_key"] for j in listed}
    assert one["display_name"] == "Test Job"
    started = [run["started_at"] for run in history]
    assert len(started) == 2 and started == sorted(started, reverse=True)
    assert "between 1 and 200" in too_many


async def test_a_job_is_turned_off_and_on_and_reset(worker_db: Maker) -> None:
    token = await _seed(worker_db, retry_count=3, failed_runs=2)
    async with mcp_http() as http:
        caller = McpCaller(http, token)
        off = await caller.ok("disable_scheduler_job", job=JOB)
        assert (await _job(worker_db)).enabled is False
        on = await caller.ok("enable_scheduler_job", job=JOB)
        assert (await _job(worker_db)).enabled is True
        assert (await _job(worker_db)).failed_runs == 2
        await caller.ok("disable_scheduler_job", job=JOB)
        await caller.ok("reset_scheduler_job", job=JOB)

    assert off["enabled"] is False and on["enabled"] is True
    job = await _job(worker_db)
    assert job.enabled is True and job.retry_count == 0 and job.failed_runs == 0


async def test_a_run_by_hand_runs_once_records_it_and_names_the_job_in_the_audit(
    worker_db: Maker, runs: list[dict[str, Any]]
) -> None:
    token = await _seed(worker_db, parameters={"days": 3})
    async with mcp_http() as http:
        result = await McpCaller(http, token).ok("run_scheduler_job", job=JOB)

    assert result["status"] == "success" and runs == [{"days": 3}]
    job = await _job(worker_db)
    assert job.total_runs == 1 and job.lease_token is None
    async with worker_db() as s:
        (call,) = (await s.scalars(select(MCPToolCall))).all()
    assert call.arguments == {"job": JOB} and call.success is True


async def test_a_failed_run_is_answered_with_its_error_and_recorded(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(**_kwargs: Any) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setitem(scheduler_service.job_functions, "test_noop", _boom)
    token = await _seed(worker_db)
    async with mcp_http() as http:
        result = await McpCaller(http, token).ok("run_scheduler_job", job=JOB)

    assert result["status"] == "failed" and result["error"] == "disk full"
    job = await _job(worker_db)
    assert job.failed_runs == 1 and job.lease_token is None


async def test_a_run_while_the_job_runs_is_refused(
    worker_db: Maker, runs: list[dict[str, Any]]
) -> None:
    token = await _seed(
        worker_db,
        lease_token=uuid4(),
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    async with mcp_http() as http:
        text = await McpCaller(http, token).refused("run_scheduler_job", job=JOB)

    assert "running" in text and runs == []


@pytest.mark.parametrize(
    "tool",
    [
        "get_scheduler_job",
        "get_scheduler_job_history",
        "enable_scheduler_job",
        "disable_scheduler_job",
        "run_scheduler_job",
        "reset_scheduler_job",
    ],
)
async def test_an_unknown_job_is_not_found(worker_db: Maker, tool: str) -> None:
    token = await _seed(worker_db)
    async with mcp_http() as http:
        caller = McpCaller(http, token)
        unknown = await caller.refused(tool, job="nope")
        missing = await caller.refused(tool)

    assert "not found" in unknown and "job is required" in missing
