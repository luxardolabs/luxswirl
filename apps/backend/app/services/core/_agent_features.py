"""Which agents can run a check that needs a feature not every agent has.

An agent names its features with each heartbeat (`app.shared.agent_protocol`). One
that does not know `accepted_statuses` would ignore it, judge the site by 200 and
report a healthy one down. So such a check is refused while an agent that would run
it cannot judge it, and is never served to one: an agent can come to run a check
after it is saved (a move, a tag, an older version put back).
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_features import can_judge
from app.core.exceptions import ValidationException
from app.crud.agent_crud import AgentCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.agent_features")

# How many agents a refusal names.
_NAMED = 5


@dataclass(frozen=True)
class Judging:
    """What a check is judged by, and what decides the agents that judge it."""

    statuses: frozenset[str]
    agent: Agent
    mode: str | None
    selector: dict[str, Any] | None


def judging(check: Check, changes: Mapping[str, Any] | None = None) -> Judging:
    """How a stored check is judged, once `changes` place it."""
    changes = changes or {}
    return Judging(
        statuses=frozenset(check.accepted_statuses or ()),
        agent=check.agent,
        mode=changes.get("assignment_mode", check.assignment_mode),
        selector=changes.get("agent_selector", check.agent_selector),
    )


async def _judges(db: AsyncSession, judged: Judging) -> Sequence[Agent]:
    """The agents that would run the check: its own for a manual one, each active
    agent its selector matches for another."""
    if judged.mode in (None, AssignmentMode.MANUAL):
        return [judged.agent]
    return AgentAssignmentCoreService.filter_agents_by_selector(
        await AgentCRUD.list_active_unloaded(db), judged.selector
    )


def _any_able(agents: Sequence[Agent], judged: Judging) -> bool:
    return any(can_judge(agent.features, judged.statuses) for agent in agents)


async def require_judged(
    db: AsyncSession, after: Judging, before: Judging | None = None
) -> None:
    """Refuse several statuses on a check that an agent too old for them would run.

    A change is judged by what it adds: one that leaves the statuses as they are
    (in any order) asks only the agents it brings to the check, so one that brings
    none (a selector spelled another way, a placed check's new owner, another field)
    is not refused. One that takes away the last agent able to judge them asks every
    agent it leaves, since none of them would run the check.

    Raises:
        ValidationException: One would. It names the agents to update.
    """
    if not after.statuses or after == before:
        return
    judges = await _judges(db, after)
    if before is not None and before.statuses == after.statuses:
        known = await _judges(db, before)
        if _any_able(judges, after) or not _any_able(known, after):
            known_ids = {agent.id for agent in known}
            judges = [agent for agent in judges if agent.id not in known_ids]
    old = [a for a in judges if not can_judge(a.features, after.statuses)]
    if not old:
        return
    names = ", ".join(a.agent_name or a.hostname or str(a.id) for a in old[:_NAMED])
    more = f" and {len(old) - _NAMED} more" if len(old) > _NAMED else ""
    raise ValidationException(
        "Several accepted statuses need an agent that can judge them. Update these "
        f"agents, or use one expected status: {names}{more}"
    )


def judged_by(
    checks: Sequence[Check], agent_id: UUID, features: Collection[str]
) -> list[Check]:
    """The checks an agent with `features` can judge; each other is left out of what
    it is served, and logged."""
    kept = [check for check in checks if can_judge(features, check.accepted_statuses)]
    if len(kept) < len(checks):
        logger.warning(
            "Checks not served: the agent cannot judge their accepted statuses",
            extra={"agent_id": str(agent_id), "check_count": len(checks) - len(kept)},
        )
    return kept
