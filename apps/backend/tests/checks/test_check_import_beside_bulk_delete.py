"""An import and a bulk delete of checks, and a bulk delete beside an agent delete.

An import overwriting or creating entries whose parents a bulk delete
removes, whichever of child and parent has the lower id, never deadlocks:
the import takes every dependency lock it needs at its start, before any
row. A bulk delete and an agent delete whose checks depend on each other's
run one after the other. A bulk delete of 10,000 checks takes its locks.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import (
    CheckBusyException,
    CheckNotFoundException,
    ValidationException,
)
from app.crud.agent_crud import AgentCRUD
from app.models.check_model import Check
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LOW = UUID("00000000-0000-4000-8000-000000000621")
HIGH = UUID("ffffffff-ffff-4fff-bfff-fffffffff621")
OK = (CheckBusyException, CheckNotFoundException, ValidationException)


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


def _pause_after_import_locks(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """The import pauses right after it takes its locks, before any entry."""
    held = asyncio.Event()
    real = CheckCoreService.list_checks_for_agent

    async def paused(db: AsyncSession, agent_id: UUID) -> Any:
        rows = await real(db, agent_id)
        if not held.is_set():
            held.set()
            await asyncio.sleep(1.5)
        return rows

    monkeypatch.setattr(CheckCoreService, "list_checks_for_agent", paused)
    return held


async def _import_vs_bulk_delete(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    child_id: UUID,
    parent_id: UUID,
    *,
    delete_ids: list[UUID],
    overwrite: bool = True,
) -> list[str]:
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    await _check(worker_db, a_id, parent_id)
    await _check(worker_db, b_id, child_id, display_name="c1")
    held = _pause_after_import_locks(monkeypatch)
    entries = [
        {
            "name": "c1" if overwrite else "c-new",
            "check_type": "ping",
            "target": "192.0.2.7",
            "depends_on_check_id": str(parent_id),
        }
    ]
    errors: list[str] = []
    result: dict[str, Any] = {}
    outcome: dict[str, Any] = {}

    async def run_import() -> None:
        async with worker_db() as i:
            try:
                result.update(
                    await CheckTransferCoreService.bulk_import_checks(
                        i, b_id, entries, overwrite, actor_is_admin=True
                    )
                )
                await i.commit()
            except OK:
                pass
            except Exception as exc:
                errors.append("import: " + type(exc).__name__ + str(exc)[:300])

    async def run_bulk() -> None:
        await asyncio.wait_for(held.wait(), 10)
        async with worker_db() as b:
            outcome.update(
                await CheckCoreService.bulk_delete(b, delete_ids, actor_is_admin=True)
            )
            await b.commit()

    await asyncio.wait_for(asyncio.gather(run_import(), run_bulk()), 30)
    for err in [*result.get("errors", []), *result.get("not_linked", [])]:
        errors.append("import entry: " + str(err)[:300])
    for err in [*outcome.get("errors", []), *outcome.get("not_linked", [])]:
        errors.append("bulk delete: " + str(err)[:300])
    return errors


async def test_import_overwrite_child_below_parent_vs_bulk_delete_of_both(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _import_vs_bulk_delete(
        worker_db, monkeypatch, LOW, HIGH, delete_ids=[LOW, HIGH]
    )
    assert not errors, errors


async def test_import_overwrite_child_above_parent_vs_bulk_delete_of_both(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _import_vs_bulk_delete(
        worker_db, monkeypatch, HIGH, LOW, delete_ids=[LOW, HIGH]
    )
    assert not errors, errors


async def test_import_create_vs_bulk_delete_of_parent_alone(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new entry naming P by id, against a bulk delete of P alone: the
    import holds P FOR KEY SHARE, then create_check takes P's dependency lock."""
    errors = await _import_vs_bulk_delete(
        worker_db, monkeypatch, HIGH, LOW, delete_ids=[LOW], overwrite=False
    )
    assert not errors, errors


async def test_bulk_delete_of_child_alone(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the bulk delete removes only C (not the parent the import
    holds): it is not held up by the import's KEY SHARE and no cycle forms."""
    errors = await _import_vs_bulk_delete(
        worker_db, monkeypatch, HIGH, LOW, delete_ids=[HIGH], overwrite=False
    )
    assert not errors, errors


# -- 2. a bulk delete of BULK_MAX checks takes one advisory lock per check ----


async def _bulk_delete_many(worker_db: Any, n: int) -> tuple[dict[str, Any], int]:
    agent_id = await _agent(worker_db)
    async with worker_db() as s:
        s.add_all([make_check(agent_id=agent_id) for _ in range(n)])
        await s.commit()
    async with worker_db() as s:
        ids = list(
            (await s.scalars(select(Check.id).where(Check.agent_id == agent_id))).all()
        )
    async with worker_db() as b:
        outcome = await CheckCoreService.bulk_delete(b, ids, actor_is_admin=True)
        await b.commit()
    async with worker_db() as s:
        left = len(
            (await s.scalars(select(Check.id).where(Check.agent_id == agent_id))).all()
        )
    return outcome, left


async def test_bulk_delete_of_bulk_max_checks(worker_db: Any) -> None:
    """BULK_MAX (10,000) is what the admin API and web accept."""
    outcome, left = await _bulk_delete_many(worker_db, 10_000)
    assert left == 0, (left, str(outcome.get("errors", [])[:1])[:400])


async def test_bulk_delete_of_500_checks(worker_db: Any) -> None:
    outcome, left = await _bulk_delete_many(worker_db, 500)
    assert left == 0, (left, str(outcome.get("errors", [])[:1])[:400])


# -- 3. an agent delete beside a bulk delete, dependencies crossing agents ---


async def _agent_delete_vs_bulk_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, *, crossing: bool
) -> list[str]:
    """A owns P and Y; B owns X and Q. X depends on P; with `crossing`, Y
    depends on Q. A's delete holds P and Y, then clears X's parent; the bulk
    delete of {X, Q} holds X and Q, then clears Y's parent."""

    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    p = UUID("00000000-0000-4000-8000-0000000006a1")
    y = UUID("00000000-0000-4000-8000-0000000006a2")
    x = UUID("00000000-0000-4000-8000-0000000006b1")
    q = UUID("00000000-0000-4000-8000-0000000006b2")
    await _check(worker_db, a_id, p)
    await _check(worker_db, b_id, q)
    await _check(worker_db, a_id, y, depends_on_check_id=q if crossing else None)
    await _check(worker_db, b_id, x, depends_on_check_id=p)
    holding = asyncio.Event()
    real_lock = AgentCRUD.lock

    async def paused_lock(db: AsyncSession, locked_id: UUID) -> None:
        holding.set()
        await asyncio.sleep(1.5)
        await real_lock(db, locked_id)

    monkeypatch.setattr(AgentCRUD, "lock", paused_lock)
    errors: list[str] = []
    outcome: dict[str, Any] = {}

    async def run_agent_delete() -> None:
        async with worker_db() as d:
            try:
                await AgentCoreService.delete_agent(d, a_id, actor_is_admin=True)
                await d.commit()
            except OK:
                pass
            except Exception as exc:
                errors.append("agent delete: " + type(exc).__name__ + str(exc)[:200])

    async def run_bulk() -> None:
        await asyncio.wait_for(holding.wait(), 10)
        async with worker_db() as b:
            outcome.update(
                await CheckCoreService.bulk_delete(b, [x, q], actor_is_admin=True)
            )
            await b.commit()

    await asyncio.wait_for(asyncio.gather(run_agent_delete(), run_bulk()), 30)
    for err in [*outcome.get("errors", []), *outcome.get("not_linked", [])]:
        errors.append("bulk delete: " + str(err)[:300])
    return errors


async def test_agent_delete_vs_bulk_delete_crossing_dependencies(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _agent_delete_vs_bulk_delete(worker_db, monkeypatch, crossing=True)
    assert not errors, errors


async def test_agent_delete_vs_bulk_delete_one_way(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _agent_delete_vs_bulk_delete(worker_db, monkeypatch, crossing=False)
    assert not errors, errors
