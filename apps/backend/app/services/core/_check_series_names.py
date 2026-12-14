"""A check never runs on an agent beside another check of its name, type and
target host.

The two would write one metrics series: a check's series are labelled by the
agent that ran it, its name, its type and its target's origin
(`MetricsCollectorCoreService.update_check_result`). Two checks one agent owns
never share a name (the unique index); this covers a check placed by selector
(replicate or distribute), which runs on agents other than its owner: refused
when an agent it would run on already runs such a check, and a check whose
own agent runs such a placed check refused as well. It is judged when a check is
made, edited or moved, on the agents and checks as they are read then; an agent
that joins a selector's pool later (a rename, a retag, an approval) is not
judged.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CheckSharesSeriesException
from app.core.target_origin import target_origin
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode
from app.schemas.check_schema import CheckCreate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService

# The fields that decide which metrics series a check writes, and where.
_SERIES_FIELDS = frozenset(
    {"display_name", "check_type", "target", "assignment_mode", "agent_selector"}
)


def _runs_on(
    agent_id: UUID,
    assignment_mode: str,
    agent_selector: dict[str, Any] | None,
    active: Sequence[Agent],
) -> set[UUID]:
    """The agents a check may run on: its own for a manual check, every active
    agent its selector matches for a placed one (a distributed check may move to
    any of its pool)."""
    if assignment_mode == AssignmentMode.MANUAL:
        return {agent_id}
    return {
        agent.id
        for agent in AgentAssignmentCoreService.filter_agents_by_selector(
            active, agent_selector
        )
    }


async def require_own_series(
    db: AsyncSession,
    *,
    check_id: UUID | None,
    agent_id: UUID,
    display_name: str,
    check_type: str,
    target: str,
    assignment_mode: str,
    agent_selector: dict[str, Any] | None,
) -> None:
    """Refuse a check that would run on an agent beside another check of its
    name, type and target host, either of the two placed by selector.

    Raises:
        CheckSharesSeriesException: It would.
    """
    origin = target_origin(target)
    placed = assignment_mode != AssignmentMode.MANUAL
    others = [
        other
        for other in await CheckCRUD.namesakes(db, display_name, check_type)
        if other.id != check_id
        and target_origin(other.target) == origin
        # Two manual checks share an agent only by sharing its name, which
        # the unique index refuses.
        and (placed or other.assignment_mode != AssignmentMode.MANUAL)
    ]
    if not others:
        return
    active = await AgentCRUD.list_active_unloaded(db)
    names = {agent.id: agent.agent_name for agent in active}
    mine = _runs_on(agent_id, assignment_mode, agent_selector, active)
    for other in others:
        shared = mine & _runs_on(
            other.agent_id, other.assignment_mode, other.agent_selector, active
        )
        if shared:
            beside = min(shared, key=str)
            raise CheckSharesSeriesException(
                display_name, names.get(beside) or str(beside)
            )


async def require_own_series_for_create(
    db: AsyncSession, agent_id: UUID, data: CheckCreate
) -> None:
    """Judge a new check, as its create request asks for it."""
    await require_own_series(
        db,
        check_id=None,
        agent_id=agent_id,
        display_name=data.display_name,
        check_type=data.check_type,
        target=data.target,
        assignment_mode=data.assignment_mode,
        agent_selector=data.agent_selector,
    )


async def require_own_series_for_update(
    db: AsyncSession, check: Check, changes: dict[str, Any]
) -> None:
    """Judge an edit when it changes where the check runs or what series it
    writes; a form sends every field, changed or not, and an edit that leaves
    them as they are is never refused."""
    if not any(
        changes[field] != getattr(check, field)
        for field in changes.keys() & _SERIES_FIELDS
    ):
        return
    after = {
        field: changes.get(field, getattr(check, field)) for field in _SERIES_FIELDS
    }
    await require_own_series(db, check_id=check.id, agent_id=check.agent_id, **after)


async def require_own_series_for_move(
    db: AsyncSession, check: Check, new_agent_id: UUID
) -> None:
    """Judge a move to `new_agent_id`. A placed check runs where its selector
    says, whoever owns it, so only a manual check's move changes where it runs."""
    if check.assignment_mode != AssignmentMode.MANUAL:
        return
    await require_own_series(
        db,
        check_id=check.id,
        agent_id=new_agent_id,
        display_name=check.display_name,
        check_type=check.check_type,
        target=check.target,
        assignment_mode=check.assignment_mode,
        agent_selector=check.agent_selector,
    )
