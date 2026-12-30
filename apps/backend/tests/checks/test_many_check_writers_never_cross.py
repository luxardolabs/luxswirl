"""Writers of many checks beside a write of one: whatever the checks' ids, the two run one
after the other, and neither is ended by a deadlock.

Each race pauses one write where it holds the rows the other needs next."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from app.crud.agent_crud import AgentCRUD
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LOW = UUID("00000000-0000-4000-8000-000000000021")
MID = UUID("77777777-7777-4777-8777-777777777721")
HIGH = UUID("ffffffff-ffff-4fff-bfff-ffffffffff21")
# Long enough for the other write to reach the rows it waits for.
PAUSE = 1.5
FINISH = 30


async def _agent(worker_db: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.commit()
        return agent.id


async def _check(worker_db: Any, agent_id: UUID, check_id: UUID, **kw: Any) -> None:
    async with worker_db() as s:
        s.add(make_check(agent_id=agent_id, id=check_id, **kw))
        await s.commit()


async def _stored(worker_db: Any) -> dict[UUID, Check]:
    async with worker_db() as s:
        return {check.id: check for check in await s.scalars(select(Check))}


def _pause_before(
    monkeypatch: pytest.MonkeyPatch, owner: type, name: str
) -> asyncio.Event:
    """The first call of `owner.name` waits a while before it goes on; the event is set
    as it is reached."""
    reached = asyncio.Event()
    real: Callable[..., Awaitable[Any]] = getattr(owner, name)

    async def paused(*args: Any, **kw: Any) -> Any:
        if not reached.is_set():
            reached.set()
            await asyncio.sleep(PAUSE)
        return await real(*args, **kw)

    monkeypatch.setattr(owner, name, staticmethod(paused))
    return reached


async def _both(
    worker_db: Any,
    reached: asyncio.Event,
    first: Callable[[AsyncSession], Awaitable[Any]],
    second: Callable[[AsyncSession], Awaitable[Any]],
) -> tuple[Any, Any]:
    """`first`, paused where it holds its rows, and `second` begun then; each in a
    transaction of its own."""

    async def run(write: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
        async with worker_db() as s:
            told = await write(s)
            await s.commit()
            return told

    begun = asyncio.create_task(run(first))
    await asyncio.wait_for(reached.wait(), FINISH)
    return await asyncio.wait_for(asyncio.gather(begun, run(second)), FINISH)


@pytest.mark.parametrize("write", ["disable", "modify"])
@pytest.mark.parametrize(
    ("child", "parent"), [(LOW, HIGH), (HIGH, LOW)], ids=["below", "above"]
)
@pytest.mark.parametrize("as_admin", [True, False], ids=["admin", "editor"])
async def test_a_bulk_write_of_a_check_and_its_dependent_beside_the_checks_delete(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    write: str,
    child: UUID,
    parent: UUID,
    as_admin: bool,
) -> None:
    agent_id = await _agent(worker_db)
    await _check(worker_db, agent_id, parent)
    await _check(worker_db, agent_id, child, depends_on_check_id=parent)
    reached = _pause_before(
        monkeypatch, CheckDependencyCoreService, "move_dependents_up"
    )

    async def bulk(s: AsyncSession) -> dict[str, Any]:
        if write == "disable":
            return await CheckCoreService.bulk_set_enabled(
                s, [parent, child], enabled=False, actor_is_admin=as_admin
            )
        return await CheckCoreService.bulk_modify(
            s,
            [parent, child],
            CheckUpdate(interval_seconds=321),
            actor_is_admin=as_admin,
        )

    _, told = await _both(
        worker_db,
        reached,
        lambda s: CheckCoreService.delete_check(s, parent, actor_is_admin=as_admin),
        bulk,
    )

    assert "deadlock" not in str(told).lower()
    left = await _stored(worker_db)
    assert left.keys() == {child}
    assert left[child].depends_on_check_id is None
    changed = left[child].enabled is False or left[child].interval_seconds == 321
    assert changed, told


async def test_a_check_moved_away_as_its_agents_delete_begins_is_kept(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delete read the agent, its checks among it, before it held any."""
    leaving, staying = await _agent(worker_db), await _agent(worker_db)
    await _check(worker_db, leaving, LOW)
    await _check(worker_db, leaving, MID)
    real = CheckDependencyCoreService.lock_agents_checks

    async def moved_first(
        db: AsyncSession, agent_id: UUID
    ) -> tuple[set[UUID], set[UUID]]:
        async with worker_db() as s:
            told = await CheckCoreService.bulk_modify(
                s, [MID], CheckUpdate(), new_agent_id=staying, actor_is_admin=True
            )
            await s.commit()
        assert told["success_count"] == 1, told
        return await real(db, agent_id)

    monkeypatch.setattr(
        CheckDependencyCoreService,
        "lock_agents_checks",
        staticmethod(moved_first),
    )
    async with worker_db() as s:
        await AgentCoreService.delete_agent(s, leaving, actor_is_admin=True)
        await s.commit()

    left = await _stored(worker_db)
    assert left.keys() == {MID}
    assert left[MID].agent_id == staying
    async with worker_db() as s:
        assert await AgentCRUD.key_share_admission(s, leaving) is None


@pytest.mark.parametrize("child", [LOW, HIGH], ids=["below", "above"])
async def test_a_child_repointed_as_a_bulk_delete_removes_both_its_parents(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, child: UUID
) -> None:
    owner, other = await _agent(worker_db), await _agent(worker_db)
    old, new = MID, HIGH if child == LOW else LOW
    await _check(worker_db, owner, old)
    await _check(worker_db, owner, new)
    await _check(worker_db, other, child, depends_on_check_id=old)
    reached = _pause_before(
        monkeypatch, CheckDependencyCoreService, "move_dependents_up"
    )

    async def repoint(s: AsyncSession) -> str:
        try:
            await CheckCoreService.update_check(
                s, child, CheckUpdate(depends_on_check_id=new), actor_is_admin=True
            )
        except Exception as refused:
            await s.rollback()
            return type(refused).__name__
        return "repointed"

    deleted, edited = await _both(
        worker_db,
        reached,
        lambda s: CheckCoreService.bulk_delete(s, [old, new], actor_is_admin=True),
        repoint,
    )

    assert (deleted["success_count"], deleted["errors"]) == (2, [])
    # The parent it asked for is gone by the time it is let on.
    assert edited in {"CheckNotFoundException", "ValidationException"}, edited
    left = await _stored(worker_db)
    assert left.keys() == {child}
    assert left[child].depends_on_check_id is None


async def test_an_import_overwriting_a_check_beside_an_edit_of_it(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The import holds the check and has yet to stamp its agent; an edit writes both."""
    agent_id = await _agent(worker_db)
    await _check(
        worker_db,
        agent_id,
        LOW,
        display_name="web",
        check_type="ping",
        target="192.0.2.1",
    )
    reached = _pause_before(monkeypatch, CheckTransferCoreService, "_link_parents")

    async def overwrite(s: AsyncSession) -> dict[str, Any]:
        entry = {"name": "web", "check_type": "ping", "target": "192.0.2.1"}
        return await CheckTransferCoreService.bulk_import_checks(
            s,
            agent_id,
            [{**entry, "interval": 77}],
            overwrite=True,
            actor_is_admin=True,
        )

    async def edit(s: AsyncSession) -> None:
        await CheckCoreService.update_check(
            s, LOW, CheckUpdate(timeout_seconds=9), actor_is_admin=True
        )

    imported, _ = await _both(worker_db, reached, overwrite, edit)

    assert imported["errors"] == [], imported
    check = (await _stored(worker_db))[LOW]
    assert (check.interval_seconds, check.timeout_seconds) == (77, 9)
