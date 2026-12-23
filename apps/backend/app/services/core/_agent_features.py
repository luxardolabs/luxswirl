"""Which agents can run a check that needs a feature not every agent has.

An agent names its features with each heartbeat (`app.shared.agent_protocol`). One
that does not know `accepted_statuses` would ignore it, judge the site by 200 and
report a healthy one down. So such a check is refused while an agent that would run
it cannot judge it, and is never served to one: an agent can come to run a check
after it is saved (a move, a tag, an older version put back).
"""

from collections.abc import Collection, Mapping, Sequence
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


def judged_where(check: Check, changes: Mapping[str, Any] | None = None) -> object:
    """What decides who must judge a check and by what: its type, its statuses, and
    where it runs, as `changes` leave them. A change that leaves it equal asks no
    agent anything."""
    changes = changes or {}
    return (
        check.accepted_statuses,
        *(
            changes.get(field, getattr(check, field))
            for field in ("check_type", "assignment_mode", "agent_selector")
        ),
    )


async def require_statuses_judged(
    db: AsyncSession,
    accepted_statuses: Sequence[str] | None,
    *,
    agent: Agent,
    mode: str | None,
    selector: dict[str, Any] | None,
) -> None:
    """Refuse `accepted_statuses` on a check that an agent too old for it would run:
    `agent` for a manual check, each active agent its selector matches for another.

    Raises:
        ValidationException: One would. It names the agents to update.
    """
    if not accepted_statuses:
        return
    runners: Sequence[Agent] = [agent]
    if mode not in (None, AssignmentMode.MANUAL):
        runners = AgentAssignmentCoreService.filter_agents_by_selector(
            await AgentCRUD.list_active_unloaded(db), selector
        )
    old = [a for a in runners if not can_judge(a.features, accepted_statuses)]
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
