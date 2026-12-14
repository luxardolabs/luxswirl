"""A check never runs on an agent beside another check of its name, type and
target host.

The two would write one metrics series: a check's series are labelled by the
agent that ran it, its name, its type and its target's origin
(`MetricsCollectorCoreService.update_check_result`). Two checks one agent owns
never share a name (the unique index); this covers a check placed by selector
(replicate or distribute), which runs on agents other than its owner.

A write is refused when it adds a pair (another check, an agent) on which the
two would share a series: what the check shares before the write is compared
with what it would share after it, so a write that leaves where and as what it
runs as it is (a selector spelled another way, a manual check's leftover
selector, a placed check moved to another owner) is never refused, even for a
pair that already shares a series. It is judged when a check is made, edited or
moved, on the agents and checks as they are read then; an agent that joins a
selector's pool later (a rename, a retag, an approval) is not judged.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol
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
_SERIES_FIELDS = (
    "display_name",
    "check_type",
    "target",
    "assignment_mode",
    "agent_selector",
)


@dataclass(frozen=True)
class _Placement:
    """What decides a check's series and where it writes them."""

    agent_id: UUID
    display_name: str
    check_type: str
    target: str
    assignment_mode: str
    agent_selector: dict[str, Any] | None


def _runs_on(placement: _Placement, active: Sequence[Agent]) -> set[UUID]:
    """The agents a check may run on: its own for a manual check, every active
    agent its selector matches for a placed one (a distributed check may move to
    any of its pool)."""
    if placement.assignment_mode == AssignmentMode.MANUAL:
        return {placement.agent_id}
    return {
        agent.id
        for agent in AgentAssignmentCoreService.filter_agents_by_selector(
            active, placement.agent_selector
        )
    }


class _Placed(Protocol):
    """A stored check's placing columns: a Check, or a row of `namesakes`."""

    @property
    def display_name(self) -> str: ...
    @property
    def check_type(self) -> str: ...
    @property
    def target(self) -> str: ...
    @property
    def assignment_mode(self) -> str: ...
    @property
    def agent_selector(self) -> dict[str, Any] | None: ...


def _of(check: _Placed, agent_id: UUID) -> _Placement:
    return _Placement(
        agent_id=agent_id,
        display_name=check.display_name,
        check_type=check.check_type,
        target=check.target,
        assignment_mode=check.assignment_mode,
        agent_selector=check.agent_selector,
    )


async def _shared(
    db: AsyncSession,
    check_id: UUID | None,
    placement: _Placement,
    active: Sequence[Agent],
) -> set[tuple[UUID, UUID]]:
    """Each (other check, agent) on which `placement` would share a series,
    either of the two placed by selector. Two manual checks share an agent only
    by sharing its name, which the unique index refuses."""
    origin = target_origin(placement.target)
    placed = placement.assignment_mode != AssignmentMode.MANUAL
    mine = _runs_on(placement, active)
    pairs: set[tuple[UUID, UUID]] = set()
    for other in await CheckCRUD.namesakes(
        db, placement.display_name, placement.check_type
    ):
        if other.id == check_id or target_origin(other.target) != origin:
            continue
        if not placed and other.assignment_mode == AssignmentMode.MANUAL:
            continue
        theirs = _runs_on(_of(other, other.agent_id), active)
        pairs.update((other.id, agent_id) for agent_id in mine & theirs)
    return pairs


async def _require_no_new_pair(
    db: AsyncSession,
    check_id: UUID | None,
    before: _Placement | None,
    after: _Placement,
) -> None:
    """Refuse `after` when it shares a series on a pair `before` did not.

    Raises:
        CheckSharesSeriesException: It does.
    """
    active = await AgentCRUD.list_active_unloaded(db)
    added = await _shared(db, check_id, after, active)
    if added and before is not None:
        added -= await _shared(db, check_id, before, active)
    if not added:
        return
    names = {agent.id: agent.agent_name for agent in active}
    _other, beside = min(added, key=str)
    raise CheckSharesSeriesException(
        after.display_name, names.get(beside) or str(beside)
    )


async def require_own_series_for_create(
    db: AsyncSession, agent_id: UUID, data: CheckCreate
) -> None:
    """Judge a new check, as its create request asks for it."""
    await _require_no_new_pair(
        db,
        None,
        None,
        _Placement(
            agent_id=agent_id,
            display_name=data.display_name,
            check_type=data.check_type,
            target=data.target,
            assignment_mode=data.assignment_mode,
            agent_selector=data.agent_selector,
        ),
    )


async def require_own_series_for_update(
    db: AsyncSession, check: Check, changes: dict[str, Any]
) -> None:
    """Judge an edit by what it changes: refused only for a pair it adds."""
    before = _of(check, check.agent_id)
    after = _Placement(
        agent_id=check.agent_id,
        **{
            field: changes.get(field, getattr(before, field))
            for field in _SERIES_FIELDS
        },
    )
    if after == before:
        return
    await _require_no_new_pair(db, check.id, before, after)


async def require_own_series_for_move(
    db: AsyncSession, check: Check, new_agent_id: UUID
) -> None:
    """Judge a move to `new_agent_id` by what it changes: a placed check runs
    where its selector says, whoever owns it, so its move adds no pair."""
    await _require_no_new_pair(
        db, check.id, _of(check, check.agent_id), _of(check, new_agent_id)
    )
