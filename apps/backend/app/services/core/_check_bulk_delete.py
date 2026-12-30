"""The last step of a delete of many checks: done as a job, or left out as a dry run."""

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes

from app.core.datetime_utils import utc_now
from app.crud.check_crud import CheckCRUD
from app.services.core.check_dependency_core_service import CheckDependencyCoreService

# Given the checks, their rows held, and what is held for their dependents to move to.
type LastStep = Callable[[AsyncSession, list[UUID], set[UUID]], Awaitable[int]]


async def touch_agents_of(db: AsyncSession, check_ids: list[UUID]) -> None:
    """Bump checks_updated_at on every agent owning one of `check_ids`, so each reloads
    its config on its next heartbeat."""
    checks = await CheckCRUD.get_with_agent_by_ids(db, check_ids)
    for agent in {check.agent for check in checks}:
        agent.checks_updated_at = utc_now()
        attributes.flag_modified(agent, "checks_updated_at")


async def delete_all(db: AsyncSession, check_ids: list[UUID], held: set[UUID]) -> int:
    """Delete the checks and their results; how many. The agents that depend on one are
    moved first, in another session, which waits for each row this one has written."""
    await CheckDependencyCoreService.move_agents_up(db, check_ids, held)
    await touch_agents_of(db, check_ids)
    return await CheckCRUD.bulk_delete_by_ids(db, check_ids)


async def delete_none(db: AsyncSession, check_ids: list[UUID], _held: set[UUID]) -> int:
    """How many `delete_all` would delete: for a request, which rolls back the rest. It
    moves no agent, since that is another transaction's."""
    await touch_agents_of(db, check_ids)
    return len(await CheckCRUD.get_checks_by_ids(db, check_ids))
