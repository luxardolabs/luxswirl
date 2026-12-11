"""A check write pointing a child at a parent, beside a bulk delete of both.

An edit or a dependents PUT that points child C at parent P, and a bulk
delete removing both, run one after the other (both take the dependency lock
on C and P before any row), whichever of C and P has the lower id.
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
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LOW = UUID("00000000-0000-4000-8000-000000000011")
HIGH = UUID("ffffffff-ffff-4fff-bfff-fffffffffff9")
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


def _pause_after_parent_key_share(session: AsyncSession) -> asyncio.Event:
    """The edit pauses right after it holds a parent FOR KEY SHARE."""
    held = asyncio.Event()
    real_execute = session.execute

    async def execute(statement: Any, *args: Any, **kw: Any) -> Any:
        result = await real_execute(statement, *args, **kw)
        arg = getattr(statement, "_for_update_arg", None)
        if arg is not None and arg.read and arg.key_share and not held.is_set():
            held.set()
            await asyncio.sleep(1.5)
        return result

    setattr(session, "execute", execute)  # noqa: B010 - instance-level patch of one session only, mypy refuses method assignment
    return held


async def _edit_vs_bulk_delete(
    worker_db: Any, child_id: UUID, parent_id: UUID, *, via_dependents: bool = False
) -> list[str]:
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    await _check(worker_db, a_id, parent_id)
    await _check(worker_db, b_id, child_id)
    errors: list[str] = []
    outcome: dict[str, Any] = {}

    async with worker_db() as e:
        held = _pause_after_parent_key_share(e)

        async def bulk() -> None:
            await asyncio.wait_for(held.wait(), 10)
            async with worker_db() as b:
                outcome.update(
                    await CheckCoreService.bulk_delete(
                        b, [child_id, parent_id], actor_is_admin=True
                    )
                )
                await b.commit()

        task = asyncio.create_task(bulk())
        try:
            if via_dependents:
                await CheckDependencyCoreService.set_dependents(
                    e, parent_id, [child_id], actor_is_admin=True
                )
            else:
                await CheckCoreService.update_check(
                    e,
                    child_id,
                    CheckUpdate(depends_on_check_id=parent_id),
                    actor_is_admin=True,
                    skip_config_update=True,
                )
            await e.commit()
        except OK:
            pass
        except Exception as exc:
            errors.append("edit: " + type(exc).__name__ + str(exc)[:300])
            await e.rollback()
        await task
    for err in outcome.get("errors", []):
        errors.append("bulk delete: " + str(err)[:300])
    return errors


async def test_edit_repoint_child_below_parent_vs_bulk_delete_of_both(
    worker_db: Any,
) -> None:
    """Child id below parent id: the bulk delete holds the child, waits for
    the parent the edit holds; the edit waits for the child. Deadlock."""
    errors = await _edit_vs_bulk_delete(worker_db, LOW, HIGH)
    assert not errors, errors


async def test_child_above_parent_vs_bulk_delete_of_both(
    worker_db: Any,
) -> None:
    """Control: child id above parent id, both take the parent first."""
    errors = await _edit_vs_bulk_delete(worker_db, HIGH, LOW)
    assert not errors, errors


async def test_dependents_put_attach_child_below_parent_vs_bulk_delete(
    worker_db: Any,
) -> None:
    """The dependents PUT holds the parent FOR KEY SHARE, then the child."""
    errors = await _edit_vs_bulk_delete(worker_db, LOW, HIGH, via_dependents=True)
    assert not errors, errors
