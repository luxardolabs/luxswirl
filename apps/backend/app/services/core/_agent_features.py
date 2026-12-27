"""Which agents can run a check that needs a feature not every agent has.

An agent names its features with each heartbeat (`app.shared.agent_protocol`). One
that does not know `accepted_statuses` would ignore it, judge the site by 200 and
report a healthy one down; one that does not know `assertions` would report a site up
whatever its page says, and one that does not know `latency_fail_ms` however slow it
is. So such a check is refused while an agent that would run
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
from app.shared.agent_protocol import (
    FEATURE_ASSERTIONS,
    FEATURE_LATENCY_LIMIT,
    FEATURE_REQUEST,
    FEATURE_SCRIPT_PARAMS,
    FEATURE_SECRETS,
    FEATURE_TCP_TLS,
)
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
    fail_ms = changes.get("latency_fail_ms", check.latency_fail_ms)
    needed = needed_features(check_type, config, fail_ms)
    return Judging(
        rules=judging_rules(config, fail_ms)
        | (needed & {FEATURE_SECRETS, FEATURE_SCRIPT_PARAMS}),
        needed=needed,
        agent=check.agent,
        mode=changes.get("assignment_mode", check.assignment_mode),
        selector=changes.get("agent_selector", check.agent_selector),
    )


def secrets_refusal(agents: Sequence[Agent]) -> str:
    """What to change on `agents`, one of which takes no secrets."""
    say = []
    if any(FEATURE_REQUEST not in (agent.features or ()) for agent in agents):
        say.append("An agent of an earlier release takes no secrets: update it.")
    if any(
        FEATURE_REQUEST in (agent.features or ())
        and FEATURE_SECRETS not in (agent.features or ())
        for agent in agents
    ):
        # It knows of them, and does not ask for what would be read on its way.
        say.append(
            "An agent that reaches its server over plain http takes no secrets: set its "
            "LUXSWIRL_SERVER_URL to an https address, or, on a network of your own, "
            "LUXSWIRL_ALLOW_SECRETS_OVER_HTTP=true on the agent, and restart it."
        )
    return " ".join(say)


async def judges(db: AsyncSession, judged: Judging) -> Sequence[Agent]:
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
    """Refuse several statuses, assertions, or a limit its latency fails at, on a
    check that an agent too old for them would run.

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
    asked = await judges(db, after)
    if before is not None and before.rules == after.rules:
        known = await judges(db, before)
        if _any_able(asked, after) or not _any_able(known, after):
            known_ids = {agent.id for agent in known}
            asked = [agent for agent in asked if agent.id not in known_ids]
    old = [a for a in asked if not can_judge(a.features, after.needed)]
    if not old:
        return
    names = ", ".join(a.agent_name or a.hostname or str(a.id) for a in old[:_NAMED])
    more = f" and {len(old) - _NAMED} more" if len(old) > _NAMED else ""
    if FEATURE_LATENCY_LIMIT in after.needed and any(
        not can_judge(agent.features, {FEATURE_LATENCY_LIMIT}) for agent in old
    ):
        raise ValidationException(
            "A latency that fails the check needs an agent that can judge it. Update "
            f"these agents, or leave latency_fail_ms out: {names}{more}"
        )
    if FEATURE_TCP_TLS in after.needed:
        raise ValidationException(
            "TLS on a TCP check needs an agent that can do it. Update these agents: "
            f"{names}{more}"
        )
    if FEATURE_SECRETS in after.needed and any(
        not can_judge(agent.features, {FEATURE_SECRETS}) for agent in old
    ):
        raise ValidationException(f"{secrets_refusal(old)} The agents: {names}{more}")
    if FEATURE_SCRIPT_PARAMS in after.needed:
        raise ValidationException(
            "A shared script, or one given its target, parameters or secrets, needs an "
            f"agent that can hand them to it. Update these agents: {names}{more}"
        )
    if FEATURE_REQUEST in after.needed:
        raise ValidationException(
            "Headers, a body or connect_to need an agent that can send them. Update "
            f"these agents: {names}{more}"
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
            "Checks not served: the agent lacks a feature they need",
            extra={"agent_id": str(agent_id), "check_count": len(checks) - len(kept)},
        )
    return kept
