"""A bulk delete's refused checks, and a skipped stale-agent cleanup run.

A synthetic check a non-admin's bulk delete refuses is not held by the job,
so an admin's own delete of it goes through while the job runs; and a stale
cleanup run skipped because a bulk check write holds the lock is recorded
as skipped, naming no agent as cleaned.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckBusyException
from app.crud.check_crud import CheckCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.services.core.check_core_service import CheckCoreService
from app.services.core.cleanup_core_service import cleanup_stale_agents
from fixtures.factories import make_agent, make_check
from sqlalchemy import select, text

pytestmark = pytest.mark.integration

SCRIPT = "async def run(page):\n    await page.goto('https://example.invalid')\n"


async def _agent(worker_db: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.commit()
        return agent.id


async def _checks(worker_db: Any, agent_id: UUID) -> tuple[UUID, UUID, UUID]:
    """The plain check on `agent_id`; the synthetic ones on another agent, so
    the job's touch of the plain check's agent row holds nothing they need."""
    synth_agent = await _agent(worker_db)
    async with worker_db() as s:
        plain = make_check(agent_id=agent_id, display_name="plain")
        synth = make_check(
            agent_id=synth_agent,
            display_name="synth",
            check_type="synthetic",
            target="https://example.invalid",
            script_code=SCRIPT,
        )
        other = make_check(
            agent_id=synth_agent,
            display_name="other-synth",
            check_type="synthetic",
            target="https://example.invalid",
            script_code=SCRIPT,
        )
        s.add_all([plain, synth, other])
        await s.commit()
        return plain.id, synth.id, other.id


async def _exists(worker_db: Any, check_id: UUID) -> bool:
    async with worker_db() as s:
        return (
            await s.scalar(select(Check.id).where(Check.id == check_id))
        ) is not None


async def _admin_single_delete(worker_db: Any, check_id: UUID) -> str:
    async with worker_db() as s:
        try:
            await CheckCoreService.delete_check(s, check_id, actor_is_admin=True)
            await s.commit()
        except CheckBusyException:
            return "busy"
    return "deleted"


async def _with_editor_bulk_delete_running(
    worker_db: Any, selection: list[UUID], target: UUID
) -> tuple[str, dict[str, Any]]:
    """An editor's bulk delete of `selection` mid-job (its transaction open, as
    while its cascade runs); an admin's single delete of `target` beside it."""
    async with worker_db() as job:
        await job.execute(text("SET LOCAL statement_timeout = 0"))
        result = await CheckCoreService.bulk_delete(
            job, selection, actor_is_admin=False
        )
        outcome = await asyncio.wait_for(_admin_single_delete(worker_db, target), 10)
        await job.rollback()
    return outcome, result


async def test_admin_deletes_synthetic_beside_bulk_delete_without_it(
    worker_db: Any,
) -> None:
    """Control: the same job running, but its selection does not name the
    synthetic check: the admin's delete goes through."""
    agent_id = await _agent(worker_db)
    plain, synth, _ = await _checks(worker_db, agent_id)
    outcome, _ = await _with_editor_bulk_delete_running(worker_db, [plain], synth)
    assert outcome == "deleted"
    assert not await _exists(worker_db, synth)


async def test_admin_delete_of_a_synthetic_check_an_editor_bulk_delete_refused(
    worker_db: Any,
) -> None:
    """The editor's job refuses the synthetic check and never holds its row,
    yet the admin's delete of it is answered busy while the job runs."""
    agent_id = await _agent(worker_db)
    plain, synth, _ = await _checks(worker_db, agent_id)
    outcome, result = await _with_editor_bulk_delete_running(
        worker_db, [plain, synth], synth
    )
    # The job left the synthetic check alone.
    assert result["success_count"] == 1, result
    assert outcome == "deleted", (
        "an admin's delete of a synthetic check the running bulk delete refused "
        "(and never row-locked) was answered busy: the job's dependency lock on "
        "every asked id outlives its refusal"
    )


# -- 2. the skipped stale cleanup as the scheduler records it ---------------


async def _stale_agent(worker_db: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(
            api_key_hash="x",
            approval_status="active",
            last_seen=utc_now() - timedelta(days=40),
        )
        s.add(agent)
        await s.commit()
        return agent.id


async def test_cleanup_lists_the_agents_it_deleted(worker_db: Any) -> None:
    agent_id = await _stale_agent(worker_db)
    result = await cleanup_stale_agents(inactive_days=30)
    assert result["deleted"] == 1
    assert result["agents"]
    assert not result.get("errors")


async def test_a_skipped_cleanup_is_recorded_as_skipped(
    worker_db: Any,
) -> None:
    """The scheduler stores the returned dict as the run's output and records
    SUCCESS unless it carries `errors`. A skipped run must not read as a
    success that names the stale agents as cleaned up."""
    agent_id = await _stale_agent(worker_db)
    async with worker_db() as holder:
        assert await CheckCRUD.hold_bulk_check_writes(holder)
        result = await asyncio.wait_for(cleanup_stale_agents(inactive_days=30), 10)
        await holder.rollback()
    async with worker_db() as s:
        still_there = await s.scalar(select(Agent.id).where(Agent.id == agent_id))
    assert still_there is not None
    assert result["deleted"] == 0
    assert result.get("errors") or not result["agents"], (
        f"skipped run recorded as SUCCESS listing agents it never deleted: {result}"
    )
