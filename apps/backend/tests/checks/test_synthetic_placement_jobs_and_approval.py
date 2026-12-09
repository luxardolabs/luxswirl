"""The placement lock's maintenance jobs, approval and import validation.

An admin's bulk delete judges again under its row locks and leaves a check
placed by selector meanwhile, reported "send it again", deleting the rest; an
agent delete job that finds one answers busy and fails whole, and is made when
sent again. A non-admin's approval holds the agent's row FOR UPDATE within the
request wait: behind a held heartbeat it is busy, and it judges the tags a
heartbeat committed. An import entry that cannot be read as a check (a
selector nested past the limit) is that entry's error, never a refusal of the
whole import, in merge and replace alike.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID

import pytest
from app.background.maintenance_handlers import register_all
from app.background.maintenance_worker import process_next_job
from app.core.exceptions import AuthorizationException, CheckBusyException
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import ImportMode, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.admin_check_schema import AdminBulkChecks
from app.services.core.admin_agent_core_service import AdminAgentCoreService
from app.services.core.admin_check_core_service import AdminCheckCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check, make_user
from sqlalchemy import select

pytestmark = pytest.mark.integration

TARGET = "https://127.0.0.1/"
SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://127.0.0.1/')\n"
    "    return {'status': 'success', 'steps': ['x']}\n"
)
SYNTHETIC: dict[str, Any] = {
    "check_type": "synthetic",
    "target": TARGET,
    "script_code": SCRIPT,
}
SELECTOR = {"tags": ["role:browser"]}


async def _agent(maker, **fields: Any) -> UUID:
    async with maker() as s:
        agent = make_agent(**fields)
        s.add(agent)
        await s.commit()
        return agent.id


async def _check(maker, agent_id: UUID, **fields: Any) -> UUID:
    async with maker() as s:
        check = make_check(agent_id=agent_id, **fields)
        s.add(check)
        await s.commit()
        return check.id


async def _admin(maker) -> UUID:
    async with maker() as s:
        user = make_user(role="admin")
        s.add(user)
        await s.commit()
        return user.id


async def _exists(maker, model, row_id: UUID) -> bool:
    async with maker() as s:
        return (
            await s.execute(select(model.id).where(model.id == row_id))
        ).scalar_one_or_none() is not None


async def _latest_job(maker) -> MaintenanceJob:
    async with maker() as s:
        return (
            (
                await s.execute(
                    select(MaintenanceJob).order_by(MaintenanceJob.created_at.desc())
                )
            )
            .scalars()
            .first()
        )


async def _place_by_selector_while(
    maker, check_id: UUID, started: asyncio.Event, *, guard_agent: UUID | None = None
) -> None:
    """An admin's write turning a manual synthetic check into a replicate one,
    holding (as the real write does) the placement lock, the owner's guard and
    the row, committed one second after `started` is set."""
    async with maker() as s:
        assert await CheckCRUD.hold_placement(s)
        if guard_agent is not None:
            assert await CheckCRUD.hold_synthetic_guard(s, {guard_agent})
        check = (
            await s.execute(select(Check).where(Check.id == check_id).with_for_update())
        ).scalar_one()
        check.assignment_mode = "replicate"
        check.agent_selector = SELECTOR
        await s.flush()
        started.set()
        await asyncio.sleep(1)
        await s.commit()


# ── A bulk delete judged again ──────────────────────────────────────────────────


async def test_a_bulk_delete_leaves_a_check_placed_meanwhile_and_deletes_the_rest(
    worker_db,
):
    register_all()
    owner = await _admin(worker_db)
    agent_id = await _agent(worker_db)
    placed = await _check(worker_db, agent_id, **SYNTHETIC)
    plain = await _check(worker_db, agent_id)
    async with worker_db() as s:
        await AdminCheckCoreService.enqueue_bulk_delete(
            s, owner, AdminBulkChecks(check_ids=[placed, plain]), actor_is_admin=True
        )
        await s.commit()

    started = asyncio.Event()
    writer = asyncio.create_task(_place_by_selector_while(worker_db, placed, started))
    await started.wait()
    assert await process_next_job()
    await asyncio.wait_for(writer, 10)

    job = await _latest_job(worker_db)
    assert job.status == MaintenanceJobStatus.DONE, (job.status, job.error)
    assert job.progress["success_count"] == 1, job.progress
    assert job.progress["failure_count"] == 1, job.progress
    assert any("send it again" in e for e in job.progress["errors"]), job.progress
    assert not await _exists(worker_db, Check, plain)
    assert await _exists(worker_db, Check, placed)

    # Sent again, it is deleted (the placement lock is now taken first).
    async with worker_db() as s:
        await AdminCheckCoreService.enqueue_bulk_delete(
            s, owner, AdminBulkChecks(check_ids=[placed]), actor_is_admin=True
        )
        await s.commit()
    assert await process_next_job()
    assert not await _exists(worker_db, Check, placed)


# ── An agent delete judged again ──────────────────────────────────────


async def test_an_agent_delete_job_finding_a_check_placed_meanwhile_fails_whole(
    worker_db,
):
    register_all()
    owner = await _admin(worker_db)
    agent_id = await _agent(worker_db)
    placed = await _check(worker_db, agent_id, **SYNTHETIC)
    plain = await _check(worker_db, agent_id)
    async with worker_db() as s:
        await AdminAgentCoreService.enqueue_delete(
            s, owner, agent_id, actor_is_admin=True
        )
        await s.commit()

    started = asyncio.Event()
    writer = asyncio.create_task(
        _place_by_selector_while(worker_db, placed, started, guard_agent=agent_id)
    )
    await started.wait()
    assert await process_next_job()
    await asyncio.wait_for(writer, 10)

    job = await _latest_job(worker_db)
    assert job.status == MaintenanceJobStatus.FAILED, (job.status, job.error)
    assert job.error and "Try again" in job.error, job.error
    # Nothing half-deleted.
    assert await _exists(worker_db, Agent, agent_id)
    assert await _exists(worker_db, Check, placed)
    assert await _exists(worker_db, Check, plain)

    async with worker_db() as s:
        await AdminAgentCoreService.enqueue_delete(
            s, owner, agent_id, actor_is_admin=True
        )
        await s.commit()
    assert await process_next_job()
    job = await _latest_job(worker_db)
    assert job.status == MaintenanceJobStatus.DONE, (job.status, job.error)
    assert not await _exists(worker_db, Agent, agent_id)


# ── An approval's bounded row wait ───────────────


async def _approve_as_editor(maker, agent_id: UUID) -> tuple[str, float]:
    started = time.monotonic()
    async with maker() as s:
        try:
            await AgentCoreService.approve_agent(s, agent_id, actor_is_admin=False)
        except CheckBusyException:
            await s.rollback()
            return "busy", time.monotonic() - started
        except AuthorizationException:
            await s.rollback()
            return "refused", time.monotonic() - started
        await s.commit()
    return "approved", time.monotonic() - started


async def test_an_approval_is_busy_within_its_wait_behind_a_held_heartbeat(worker_db):
    agent_id = await _agent(worker_db, approval_status="pending", tags=["a"])
    async with worker_db() as hb:
        await AgentCRUD.lock_without_key(hb, agent_id)
        outcome, took = await asyncio.wait_for(
            _approve_as_editor(worker_db, agent_id), 10
        )
        await hb.rollback()
    assert outcome == "busy"
    assert took < 4.5, took
    # The placement lock went with the refused transaction: a second approval
    # is not held up by it.
    outcome, took = await asyncio.wait_for(_approve_as_editor(worker_db, agent_id), 10)
    assert outcome == "approved", outcome
    assert took < 2, took


async def test_an_approval_waits_out_a_heartbeat_and_judges_its_tags(worker_db):
    owner = await _agent(worker_db)
    await _check(
        worker_db,
        owner,
        **SYNTHETIC,
        assignment_mode="replicate",
        agent_selector=SELECTOR,
    )
    agent_id = await _agent(worker_db, approval_status="pending", tags=["a"])

    async def heartbeat() -> None:
        async with worker_db() as hb:
            await AgentCRUD.lock_without_key(hb, agent_id)
            agent = await hb.get(Agent, agent_id)
            agent.tags = ["role:browser"]
            await hb.flush()
            await asyncio.sleep(1)
            await hb.commit()

    hb_task = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.2)
    outcome, took = await asyncio.wait_for(_approve_as_editor(worker_db, agent_id), 10)
    await hb_task
    assert outcome == "refused", outcome
    assert 0.5 < took < 4.5, took


async def test_a_heartbeat_waits_for_an_editors_approval(worker_db):
    """The reverse: the approval's FOR UPDATE (and its second lock) hold the
    heartbeat, which then sees the agent active and writes no tags."""
    agent_id = await _agent(worker_db, approval_status="pending", tags=["a"])
    async with worker_db() as editor:
        await AgentCoreService.approve_agent(editor, agent_id, actor_is_admin=False)

        async def heartbeat() -> float:
            t = time.monotonic()
            async with worker_db() as hb:
                await AgentCRUD.lock_without_key(hb, agent_id)
                await hb.rollback()
            return time.monotonic() - t

        task = asyncio.create_task(heartbeat())
        await asyncio.sleep(1)
        assert not task.done()
        await editor.commit()
    assert await asyncio.wait_for(task, 10) >= 0.9


# ── Import entries that cannot be read ──────────────


def _deep(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {"tags": ["x"]}
    for _ in range(depth):
        value = {"a": value}
    return value


def _entries() -> list[dict[str, Any]]:
    # A selector nested past Python's recursion limit: json.loads takes it
    # (its C recursion limit is far higher), the storable-text walk does not.
    return [
        {
            "name": "deep",
            "assignment_mode": "manual",
            "agent_selector": _deep(1500),
            **SYNTHETIC,
        },
        {"name": "fine", "check_type": "ping", "target": "127.0.0.1"},
    ]


@pytest.mark.parametrize("overwrite", [False, True], ids=["merge", "replace"])
async def test_an_import_entry_that_cannot_be_read_is_its_own_error(
    worker_db, overwrite
):
    """An entry that is not a valid check is that entry's error, never a
    refusal of the whole import: `replace` reads the names first
    (`_entry_names`) and gives the entry up there as the loop does."""
    agent_id = await _agent(worker_db)
    async with worker_db() as s:
        result = await CheckTransferCoreService.bulk_import_checks(
            s, agent_id, _entries(), overwrite, actor_is_admin=True
        )
        await s.commit()
    assert result["created"] == 1, result
    assert [e["check"] for e in result["errors"]] == ["deep"], result


@pytest.mark.parametrize("mode", ["merge", "replace"])
async def test_an_import_job_keeps_the_entries_it_can_read(worker_db, mode):
    """Through the real queue (params stored as JSON, decrypted, run by the
    worker): the job completes, the valid entry made, the deep one its error."""
    register_all()
    owner = await _admin(worker_db)
    agent_id = await _agent(worker_db)
    async with worker_db() as s:
        await CheckTransferCoreService.enqueue_import(
            s, owner, agent_id, ImportMode(mode), _entries()
        )
        await s.commit()
    assert await process_next_job()
    job = await _latest_job(worker_db)
    assert job.status == MaintenanceJobStatus.DONE, (job.status, job.error)
    async with worker_db() as s:
        names = set(
            (
                await s.execute(
                    select(Check.display_name).where(Check.agent_id == agent_id)
                )
            ).scalars()
        )
    assert names == {"fine"}, names
