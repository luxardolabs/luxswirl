"""An agent delete's cascade onto another agent's checks, beside edits and imports.

Deleting an agent clears the parent of other agents' checks that depend on
its checks. An edit re-pointing such a child, and an import linking children
to its checks, neither deadlock against the delete, and an edit that moved a
child elsewhere while the delete waited keeps the parent it set.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import (
    AgentNotFoundException,
    CheckBusyException,
    CheckNotFoundException,
    ValidationException,
)
from app.crud.agent_crud import AgentCRUD
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LOW = UUID("00000000-0000-4000-8000-000000000001")
MID = UUID("00000000-0000-4000-8000-000000000002")
HIGH = UUID("ffffffff-ffff-4fff-bfff-fffffffffff1")
HIGH2 = UUID("ffffffff-ffff-4fff-bfff-fffffffffff2")
OK = (
    AgentNotFoundException,
    CheckBusyException,
    CheckNotFoundException,
    ValidationException,
)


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


def _pause_delete_at_agent_row(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """The delete pauses holding its agent's checks, before its row."""
    holding = asyncio.Event()
    real_lock = AgentCRUD.lock

    async def paused_lock(db: AsyncSession, locked_id: UUID) -> None:
        holding.set()
        await asyncio.sleep(1.5)
        await real_lock(db, locked_id)

    monkeypatch.setattr(AgentCRUD, "lock", paused_lock)
    return holding


async def _delete(worker_db: Any, agent_id: UUID, errors: list[str]) -> None:
    async with worker_db() as b:
        try:
            await AgentCoreService.delete_agent(b, agent_id, actor_is_admin=True)
            await b.commit()
        except OK:
            pass
        except Exception as exc:
            errors.append("delete: " + type(exc).__name__ + str(exc)[:200])


# -- 1. an edit re-pointing a check of agent B from one parent on A to another


async def _edit_vs_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, child_id: UUID, new_parent: UUID
) -> list[str]:
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    old_parent = MID if new_parent != MID else HIGH2
    await _check(worker_db, a_id, old_parent)
    await _check(worker_db, a_id, new_parent)
    await _check(worker_db, b_id, child_id, depends_on_check_id=old_parent)
    holding = _pause_delete_at_agent_row(monkeypatch)
    errors: list[str] = []
    task = asyncio.create_task(_delete(worker_db, a_id, errors))
    await asyncio.wait_for(holding.wait(), 10)
    async with worker_db() as e:
        try:
            await CheckCoreService.update_check(
                e,
                child_id,
                CheckUpdate(depends_on_check_id=new_parent),
                actor_is_admin=True,
                skip_config_update=True,
            )
            await e.commit()
        except OK:
            pass
        except Exception as exc:
            errors.append("edit: " + type(exc).__name__ + str(exc)[:200])
    await task
    return errors


async def test_edit_repoint_child_below_parent_vs_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child's id below its new parent's: the edit holds the child, then
    waits for the new parent, which the delete holds while its cascade waits
    to clear the child's old link."""
    errors = await _edit_vs_delete(worker_db, monkeypatch, LOW, HIGH)
    assert not errors, errors


async def test_edit_repoint_child_above_parent_vs_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _edit_vs_delete(worker_db, monkeypatch, HIGH, MID)
    assert not errors, errors


# -- 2. an import onto B linking two entries to parents on A, by id ----------


async def _import_vs_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, first: UUID, second: UUID
) -> tuple[list[str], dict[str, Any]]:
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    await _check(worker_db, a_id, first)
    await _check(worker_db, a_id, second)
    linked = asyncio.Event()
    go_on = asyncio.Event()
    real_link = CheckTransferCoreService._link_parent
    calls = {"n": 0}

    async def paused_link(*args: Any, **kw: Any) -> None:
        await real_link(*args, **kw)
        calls["n"] += 1
        if calls["n"] == 1:
            linked.set()
            await go_on.wait()

    monkeypatch.setattr(CheckTransferCoreService, "_link_parent", paused_link)
    entries = [
        {
            "name": "c1",
            "check_type": "ping",
            "target": "192.0.2.1",
            "depends_on_check_id": str(first),
        },
        {
            "name": "c2",
            "check_type": "ping",
            "target": "192.0.2.2",
            "depends_on_check_id": str(second),
        },
    ]
    errors: list[str] = []
    result: dict[str, Any] = {}

    async def run_import() -> None:
        async with worker_db() as i:
            try:
                result.update(
                    await CheckTransferCoreService.bulk_import_checks(
                        i, b_id, entries, False, actor_is_admin=True
                    )
                )
                await i.commit()
            except Exception as exc:
                errors.append("import: " + type(exc).__name__ + str(exc)[:200])

    imp = asyncio.create_task(run_import())
    await asyncio.wait_for(linked.wait(), 10)
    dele = asyncio.create_task(_delete(worker_db, a_id, errors))
    await asyncio.sleep(0.5)  # the delete holds `second` (lower id), waits for `first`
    go_on.set()
    await asyncio.gather(imp, dele)
    for err in result.get("errors", []):
        errors.append("import entry: " + str(err)[:200])
    return errors, result


async def test_import_link_pass_vs_delete_of_parents_agent(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link pass holds the first entry's parent (high id), then wants the
    second's (low id); the delete holds the low one and waits for the high."""
    errors, _ = await _import_vs_delete(worker_db, monkeypatch, HIGH, LOW)
    assert not errors, errors


async def test_import_link_pass_in_id_order_vs_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors, _ = await _import_vs_delete(worker_db, monkeypatch, LOW, HIGH)
    assert not errors, errors


# -- 3. an edit moving a child off the deleted agent's parent, onto B's own --


async def test_edit_repoint_off_deleted_parent_is_kept(worker_db: Any) -> None:
    """C (on B) depends on P1 (on A). An editor re-points C at P3 (on B) and
    commits while A's delete waits on C's row: C must end pointing at P3."""
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    p1 = UUID("00000000-0000-4000-8000-0000000000a1")
    p3 = UUID("00000000-0000-4000-8000-0000000000b3")
    c = UUID("00000000-0000-4000-8000-0000000000c1")
    await _check(worker_db, a_id, p1)
    await _check(worker_db, b_id, p3)
    await _check(worker_db, b_id, c, depends_on_check_id=p1)
    errors: list[str] = []
    async with worker_db() as e:
        await CheckCoreService.update_check(
            e,
            c,
            CheckUpdate(depends_on_check_id=p3),
            actor_is_admin=True,
            skip_config_update=True,
        )
        await e.flush()
        task = asyncio.create_task(_delete(worker_db, a_id, errors))
        await asyncio.sleep(1.5)  # the delete reads C as P1's dependent, waits on C
        await e.commit()
    await task
    assert not errors, errors
    async with worker_db() as s:
        row = await s.get(Check, c)
        assert row is not None
        assert row.depends_on_check_id == p3, row.depends_on_check_id


async def test_edit_committed_before_delete_is_kept(worker_db: Any) -> None:
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    p1 = UUID("00000000-0000-4000-8000-0000000000a2")
    p3 = UUID("00000000-0000-4000-8000-0000000000b4")
    c = UUID("00000000-0000-4000-8000-0000000000c2")
    await _check(worker_db, a_id, p1)
    await _check(worker_db, b_id, p3)
    await _check(worker_db, b_id, c, depends_on_check_id=p1)
    async with worker_db() as e:
        await CheckCoreService.update_check(
            e,
            c,
            CheckUpdate(depends_on_check_id=p3),
            actor_is_admin=True,
            skip_config_update=True,
        )
        await e.commit()
    errors: list[str] = []
    await _delete(worker_db, a_id, errors)
    assert not errors, errors
    async with worker_db() as s:
        row = await s.get(Check, c)
        assert row is not None and row.depends_on_check_id == p3
