"""A bulk change that goes on for long, beside an agent's reports and single edits; and one
that fails, is cancelled or loses its connection leaves no dependency lock behind."""

from __future__ import annotations

import asyncio
import random
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.background import maintenance_handlers, maintenance_worker
from app.core.datetime_utils import utc_now
from app.core.exceptions import AgentBusyException, CheckBusyException
from app.crud.check_crud import CheckCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.models.check_model import Check
from app.models.enum_model import MaintenanceJobKind
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from fixtures.agent_reports import agent_report, check_result, send_report
from fixtures.factories import make_agent, make_check, make_user
from sqlalchemy import select, text

maintenance_handlers.register_all()
pytestmark = pytest.mark.integration

# Those on a check and on a slot of checks, as `CheckDependencyCRUD` takes them.
_DEPENDENCY_LOCKS = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
    " AND classid::bigint IN (1826301561, 1826301575) AND database ="
    " (SELECT oid FROM pg_database WHERE datname = current_database())"
)
_NO_TIMEOUT = text("SET LOCAL statement_timeout = 0")


async def _scene(
    worker_db: Any, count: int, *, linked: bool
) -> tuple[UUID, UUID, list[UUID]]:
    """An agent with `count` checks (each but the first under it, when linked), and
    another agent."""
    async with worker_db() as s:
        one = make_agent(api_key_hash="x", approval_status="active")
        two = make_agent(api_key_hash="y", approval_status="active")
        s.add_all([one, two])
        await s.flush()
        top = make_check(agent_id=one.id)
        s.add(top)
        await s.flush()
        rest = [
            make_check(agent_id=one.id, depends_on_check_id=top.id if linked else None)
            for _ in range(count - 1)
        ]
        s.add_all(rest)
        await s.commit()
        return one.id, two.id, [top.id, *(c.id for c in rest)]


async def _move(worker_db: Any, ids: list[UUID], to: UUID) -> dict[str, Any]:
    async with worker_db() as s:
        await s.execute(_NO_TIMEOUT)
        told = await CheckCoreService.bulk_modify(
            s, ids, CheckUpdate(), new_agent_id=to, actor_is_admin=True
        )
        await s.commit()
        return told


async def _locks_end(worker_db: Any) -> None:
    """The server sees a closed connection a moment later."""
    async with asyncio.timeout(20):
        while True:
            async with worker_db() as s:
                if await s.scalar(_DEPENDENCY_LOCKS) == 0:
                    return
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("order", ["id-order", "as-listed"])
async def test_an_agent_reports_while_its_checks_are_moved(
    worker_db: Any, order: str
) -> None:
    one, two, ids = await _scene(worker_db, 300, linked=False)
    chosen = sorted(ids)
    if order == "as-listed":
        random.Random(7).shuffle(chosen)
    # The day's part of check_results is made first: its making locks whole tables.
    async with worker_db() as s:
        seed = agent_report(one, check_result(ids[0], utc_now()), ahead=None)
        await send_report(s, seed, verified_key_hash="x")
        await s.commit()
    moving = asyncio.create_task(_move(worker_db, chosen, two))
    taken = 0
    while not moving.done():
        await asyncio.sleep(0.15)
        async with worker_db() as s:
            now = utc_now()
            report = agent_report(one, *(check_result(i, now) for i in ids), ahead=None)
            try:
                await send_report(s, report, verified_key_hash="x")
                await s.commit()
                taken += 1
            except AgentBusyException:
                await s.rollback()
    told = await moving
    assert taken
    assert told["failure_count"] == 0, told["errors"][:2]


@pytest.mark.parametrize("both", [False, True], ids=["parent-alone", "both-moved"])
async def test_an_edit_points_a_check_at_one_that_is_being_moved(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, both: bool
) -> None:
    """The move comes to the new parent while the edit waits for the child."""
    _, two, ids = await _scene(worker_db, 20, linked=True)
    new_parent, child = ids[1], ids[2]
    chosen = [i for i in ids if i != new_parent and (both or i != child)]
    chosen.append(new_parent)
    real = CheckCoreService._require_name_free
    at_parent, go = asyncio.Event(), asyncio.Event()

    async def slow(db: Any, agent: UUID, name: str, *, except_id: UUID) -> None:
        if except_id == new_parent:
            at_parent.set()
            await go.wait()
        await real(db, agent, name, except_id=except_id)

    monkeypatch.setattr(CheckCoreService, "_require_name_free", staticmethod(slow))
    moving = asyncio.create_task(_move(worker_db, chosen, two))
    await at_parent.wait()
    asyncio.get_running_loop().call_later(0.4, go.set)
    async with worker_db() as s:
        # Made, or told that a check is busy; never ended as a deadlock.
        try:
            await CheckCoreService.update_check(
                s,
                child,
                CheckUpdate(depends_on_check_id=new_parent),
                actor_is_admin=True,
            )
            await s.commit()
        except CheckBusyException:
            await s.rollback()
    told = await moving
    assert told["failure_count"] == 0, told["errors"][:2]


@pytest.mark.parametrize("moves", [False, True], ids=["in-place", "moved"])
async def test_a_check_deleted_before_the_change_holds_it_is_not_found(
    worker_db: Any, moves: bool
) -> None:
    _, two, ids = await _scene(worker_db, 3, linked=False)
    never = uuid4()
    async with worker_db() as delete, worker_db() as job:
        await CheckCoreService.delete_check(delete, ids[1], actor_is_admin=True)
        await job.execute(_NO_TIMEOUT)
        changing = asyncio.create_task(
            CheckCoreService.bulk_modify(
                job,
                [*ids, never],
                CheckUpdate(interval_seconds=77),
                new_agent_id=two if moves else None,
                actor_is_admin=True,
            )
        )
        # It has read the three, and waits for the one being deleted.
        await asyncio.sleep(0.7)
        assert not changing.done()
        await delete.commit()
        told = await changing
        await job.commit()

    assert sorted(told["changed_ids"]) == sorted([ids[0], ids[2]])
    assert told["errors"] == [f"Check not found: unknown:{i}" for i in (ids[1], never)]


async def _queue(worker_db: Any, ids: list[UUID]) -> UUID:
    async with worker_db() as s:
        user = make_user(role="admin")
        s.add(user)
        await s.flush()
        job = await MaintenanceJobCoreService.enqueue(
            s,
            kind=MaintenanceJobKind.BULK_CHECK_MODIFY,
            target_id=None,
            params={
                "check_ids": [str(i) for i in ids],
                "update_fields": {"interval_seconds": 77},
            },
            owner_id=user.id,
            actor_is_admin=True,
        )
        await s.commit()
        job_id: UUID = job.id
        return job_id


async def _status(worker_db: Any, job_id: UUID) -> str:
    async with worker_db() as s:
        job = await s.get(MaintenanceJob, job_id)
        return str(job.status)


@pytest.mark.parametrize("how", ["statement-fails", "connection-cut"])
@pytest.mark.parametrize("count", [50, 200], ids=["each-check", "slots"])
async def test_a_job_that_ends_under_the_locks_leaves_none(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, how: str, count: int
) -> None:
    _, _, ids = await _scene(worker_db, count, linked=True)
    real = CheckCRUD.get_locked_by_ids

    async def broken(db: Any, *args: Any, **kwargs: Any) -> Any:
        if how == "statement-fails":
            await db.execute(text("SELECT 1/0"))
        pid = await db.scalar(text("SELECT pg_backend_pid()"))
        async with worker_db() as s:
            await s.execute(text(f"SELECT pg_terminate_backend({pid})"))
            await s.commit()
        return await real(db, *args, **kwargs)

    failing = await _queue(worker_db, ids)
    with monkeypatch.context() as patch:
        patch.setattr(CheckCRUD, "get_locked_by_ids", staticmethod(broken))
        assert await maintenance_worker.process_next_job()
    assert await _status(worker_db, failing) == "failed"
    await _locks_end(worker_db)

    # The next job, on another connection of the pool or the same, does its work.
    done = await _queue(worker_db, ids)
    assert await maintenance_worker.process_next_job()
    assert await _status(worker_db, done) == "done"
    await _locks_end(worker_db)


async def test_a_job_cancelled_as_it_waits_leaves_none(worker_db: Any) -> None:
    _, _, ids = await _scene(worker_db, 200, linked=True)
    await _queue(worker_db, ids)
    async with worker_db() as other:
        assert await CheckDependencyCRUD.hold_dependency(other, [ids[5]])
        run = asyncio.create_task(maintenance_worker.process_next_job())
        await asyncio.sleep(1)
        assert not run.done()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        await other.rollback()
    await _locks_end(worker_db)


async def test_a_bulk_delete_of_more_than_it_holds_one_by_one(worker_db: Any) -> None:
    """Past 1,024 checks it holds their slots, which its own second look asks for again."""
    _, _, ids = await _scene(worker_db, 1_400, linked=True)
    async with worker_db() as s:
        await s.execute(_NO_TIMEOUT)
        told = await asyncio.wait_for(
            CheckCoreService.bulk_delete(s, ids[:1_300], actor_is_admin=True), 60
        )
        await s.commit()
    assert told["success_count"] == 1_300, told
    async with worker_db() as s:
        above = list(await s.scalars(select(Check.depends_on_check_id)))
    assert above == [None] * 100
    await _locks_end(worker_db)
