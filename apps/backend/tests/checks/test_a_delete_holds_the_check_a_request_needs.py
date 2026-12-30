"""A request that needs the row of a check another write is deleting waits for it at
most part of its statement timeout, and is then told to try again: a create that
depends on the check, a run asked of it, and a heartbeat's call, whose sender tries a
503 again and gives a 409 up. A maintenance job goes on waiting.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.exceptions import CheckBusyException, HeartbeatBusyException
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.schemas.check_schema import CheckCreate
from app.schemas.heartbeat_schema import HeartbeatCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_run_core_service import CheckRunCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from fixtures.check_runs import api
from fixtures.factories import make_agent, make_check
from fixtures.heartbeats import job_call
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

TIMEOUT_SECONDS = 1.5


async def _check(worker_db: Any) -> tuple[UUID, UUID]:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.flush()
        check = make_check(agent_id=agent.id)
        s.add(check)
        await s.commit()
        return agent.id, check.id


@asynccontextmanager
async def _being_deleted(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, agent_id: UUID
) -> AsyncIterator[asyncio.Event]:
    """A delete of the agent stopped with its checks deleted and nothing committed,
    until the event is set or the block ends."""
    holding, go_on = asyncio.Event(), asyncio.Event()
    real_lock = AgentCRUD.lock

    async def paused_lock(db: AsyncSession, locked_id: UUID) -> None:
        holding.set()
        await go_on.wait()
        await real_lock(db, locked_id)

    monkeypatch.setattr(AgentCRUD, "lock", paused_lock)

    async def delete() -> None:
        async with worker_db() as s:
            await s.execute(text("SET LOCAL idle_in_transaction_session_timeout = 0"))
            await AgentCoreService.delete_agent(s, agent_id, actor_is_admin=True)
            await s.commit()

    task = asyncio.create_task(delete())
    try:
        await asyncio.wait_for(holding.wait(), 10)
        yield go_on
    finally:
        go_on.set()
        await task


@asynccontextmanager
async def _row_held(worker_db: Any, check_id: UUID) -> AsyncIterator[None]:
    """The check's row held as a delete holds it, the delete then given up."""
    async with worker_db() as s:
        await CheckCRUD.lock_for_delete(s, check_ids=[check_id])
        try:
            yield
        finally:
            await s.rollback()


async def _refused(
    worker_db: Any, ask: Callable[[AsyncSession], Awaitable[object]]
) -> tuple[type[Exception] | None, float]:
    """What a request that asks this is answered, and after how long."""
    async with worker_db() as s:
        await s.execute(
            text(f"SET LOCAL statement_timeout = '{int(TIMEOUT_SECONDS * 1000)}ms'")
        )
        started = time.monotonic()
        try:
            await ask(s)
        except Exception as exc:  # what it is, is what the tests assert
            return type(exc), time.monotonic() - started
        finally:
            await s.rollback()
        return None, time.monotonic() - started


def _child(parent_id: UUID) -> CheckCreate:
    return CheckCreate(
        display_name="child",
        check_type="tcp",
        target="192.0.2.10:443",
        interval_seconds=60,
        timeout_seconds=5,
        depends_on_check_id=parent_id,
    )


@pytest.mark.parametrize("same_agent", [True, False])
async def test_a_create_that_depends_on_it_is_answered_busy(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, same_agent: bool
) -> None:
    agent_id, parent_id = await _check(worker_db)
    child_agent = agent_id if same_agent else (await _check(worker_db))[0]
    async with _being_deleted(worker_db, monkeypatch, agent_id):
        refused, waited = await _refused(
            worker_db,
            lambda s: CheckCoreService.create_check(s, child_agent, _child(parent_id)),
        )
    assert refused is CheckBusyException
    assert waited < TIMEOUT_SECONDS


async def test_a_run_asked_of_it_is_answered_busy(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id, check_id = await _check(worker_db)
    async with _being_deleted(worker_db, monkeypatch, agent_id):
        refused, waited = await _refused(
            worker_db,
            lambda s: CheckRunCoreService.ask_to_run(
                s,
                check_id,
                agent_id=None,
                asker_id=uuid4(),
                actor_is_admin=True,
                token_id=None,
            ),
        )
    assert refused is CheckBusyException
    assert waited < TIMEOUT_SECONDS


async def test_a_heartbeats_call_is_told_to_come_again(worker_db: Any) -> None:
    async with worker_db() as s:
        check, token = await HeartbeatCoreService.create(
            s, HeartbeatCreate(display_name="nightly", period_seconds=3600)
        )
        await s.commit()
    async with _row_held(worker_db, check.id):
        refused, waited = await _refused(
            worker_db,
            lambda s: HeartbeatCoreService.record_call(
                s, token, job_call(failed=False)
            ),
        )
        # `curl --retry` sends a 503 again, and never a 409: the call would be lost,
        # and the job blamed.
        async with api() as client:
            answered = await client.post(f"/api/v1/ping/{token}")
    assert refused is HeartbeatBusyException
    assert waited < TIMEOUT_SECONDS
    assert (answered.status_code, answered.json()["error"]) == (503, "HEARTBEAT_BUSY")
    assert answered.headers["Retry-After"] == "1"
    async with api() as client:
        assert (await client.post(f"/api/v1/ping/{token}")).status_code == 200


async def test_a_maintenance_job_waits_for_the_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id, parent_id = await _check(worker_db)
    child_agent, _ = await _check(worker_db)

    async def job() -> str:
        async with worker_db() as s:
            await s.execute(text("SET LOCAL statement_timeout = 0"))
            try:
                await CheckCoreService.create_check(s, child_agent, _child(parent_id))
            except Exception as exc:  # what it is, is what the test asserts
                return f"{type(exc).__name__}: {exc}"
            finally:
                await s.rollback()
            return "made"

    async with _being_deleted(worker_db, monkeypatch, agent_id) as go_on:
        waiting = asyncio.create_task(job())
        await asyncio.sleep(TIMEOUT_SECONDS)
        assert not waiting.done()
        go_on.set()
        told = await asyncio.wait_for(waiting, 10)
    assert told == f"ValidationException: Parent check {parent_id} not found"
