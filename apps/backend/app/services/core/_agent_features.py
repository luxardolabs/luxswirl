"""Which agents can run a check that needs a feature not every agent has.

An agent names its features with each heartbeat (`app.shared.agent_protocol`). One
that does not know `accepted_statuses` would ignore it, judge the site by 200 and
report a healthy one down; one that does not know `assertions` would report a site up
whatever its page says. So such a check is refused while an agent that would run
it cannot judge it, and is never served to one: an agent can come to run a check
after it is saved (a move, a tag, an older version put back).
"""

from collections.abc import Collection, Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_features import can_judge, needed_features
from app.core.check_config import keep_type_fields
from app.core.exceptions import ValidationException
from app.crud.agent_crud import AgentCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import FEATURED_CHECK_TYPES, AssignmentMode
from app.schemas.check_judging_schema import Judging, judging_rules
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.shared.agent_protocol import FEATURE_ASSERTIONS, FEATURE_TCP_TLS
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.agent_features")

# How many agents a refusal names.
_NAMED = 5


def judging(check: Check, changes: Mapping[str, Any] | None = None) -> Judging:
    """How a stored check is judged, once `changes` place it."""
    changes = changes or {}
    check_type = changes.get("check_type", check.check_type)
    # What another type left in the config is no rule of this one: taken for one, a
    # type change that sends the same rule would read as no change, and not be judged.
    config = (
        keep_type_fields(check.check_config or {}, check_type)
        if check_type in FEATURED_CHECK_TYPES
        else None
    )
    return Judging(
        rules=judging_rules(config),
        needed=needed_features(check_type, config),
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
    return any(can_judge(agent.features, judged.needed) for agent in agents)


async def require_judged(
    db: AsyncSession, after: Judging, before: Judging | None = None
) -> None:
    """Refuse several statuses, or assertions, on a check that an agent too old for
    them would run.

    A change is judged by what it adds: one that leaves them as they are
    (in any order) asks only the agents it brings to the check, so one that brings
    none (a selector spelled another way, a placed check's new owner, another field)
    is not refused. One that takes away the last agent able to judge them asks every
    agent it leaves, since none of them would run the check.

    Raises:
        ValidationException: One would. It names the agents to update.
    """
    if not after.needed or after == before:
        return
    judges = await _judges(db, after)
    if before is not None and before.rules == after.rules:
        known = await _judges(db, before)
        if _any_able(judges, after) or not _any_able(known, after):
            known_ids = {agent.id for agent in known}
            judges = [agent for agent in judges if agent.id not in known_ids]
    old = [a for a in judges if not can_judge(a.features, after.needed)]
    if not old:
        return
    names = ", ".join(a.agent_name or a.hostname or str(a.id) for a in old[:_NAMED])
    more = f" and {len(old) - _NAMED} more" if len(old) > _NAMED else ""
    if FEATURE_TCP_TLS in after.needed:
        raise ValidationException(
            "TLS on a TCP check needs an agent that can do it. Update these agents: "
            f"{names}{more}"
        )
    # An agent that has the later feature has the earlier one.
    if FEATURE_ASSERTIONS in after.needed:
        raise ValidationException(
            "Assertions need an agent that can judge them. Update these agents: "
            f"{names}{more}"
        )
    raise ValidationException(
        "Several accepted statuses need an agent that can judge them. Update these "
        f"agents, or use one expected status: {names}{more}"
    )


def judged_by(
    checks: Sequence[Check], agent_id: UUID, features: Collection[str]
) -> list[Check]:
    """The checks an agent with `features` can judge; each other is left out of what
    it is served, and logged."""
    kept = [check for check in checks if can_judge(features, check.needed_features)]
    if len(kept) < len(checks):
        logger.warning(
            "Checks not served: the agent cannot judge by their settings",
            extra={"agent_id": str(agent_id), "check_count": len(checks) - len(kept)},
        )
    return kept
