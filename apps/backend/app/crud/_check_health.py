"""A check's health in SQL: its current result, and the predicate on it.

Statement builders shared by the check and check-result queries. Health follows
the rule its alerts are judged by (`CheckOutageCoreService`) within the silence
threshold (app.core.liveness): a check is down while any agent that runs it now
has a failing latest result, up when every one succeeds, and unknown when none
has a result within the threshold (it never reported, or has gone silent).
"""

from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    Text,
    Uuid,
    case,
    cast,
    column,
    desc,
    func,
    literal,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.selectable import LateralFromClause

from app.core.datetime_utils import utc_now
from app.core.liveness import (
    DEFAULT_CHECK_INTERVAL_SECONDS,
    DEFAULT_MISSED_INTERVALS,
    GRACE_SECONDS,
)
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode, CheckHealthStatus

# The agents that run each check placed by a selector, by the check's id
# (`AgentAssignmentCoreService.placement`). A manual check is run by its own.
type Placement = Mapping[UUID, Sequence[UUID]]


def silent_after_seconds() -> ColumnElement[int]:
    """`app.core.liveness.silent_after(Check.interval_seconds)`, in SQL: an
    interval of 0, like none, reads as the default, as `interval or default` does,
    and the arithmetic is in bigint, so no stored interval overflows it."""
    return (
        cast(
            func.coalesce(
                func.nullif(Check.interval_seconds, 0), DEFAULT_CHECK_INTERVAL_SECONDS
            ),
            BigInteger,
        )
        * DEFAULT_MISSED_INTERVALS
        + GRACE_SECONDS
    )


def current_result(placement: Placement) -> LateralFromClause:
    """Each check's current result, joined on `true()`: of the latest results,
    within its silence threshold, of the agents that run it now, a failing one
    if there is any, else the newest. One index probe per check and agent. A
    check with none is silent, and its health unknown.

    A slow clock stamps its results old: its lag (`clock_behind_seconds`) widens
    the threshold for its own.
    """
    placed = literal(
        {
            str(check_id): [str(agent_id) for agent_id in agent_ids]
            for check_id, agent_ids in placement.items()
        },
        JSONB,
    )
    run = (
        func.jsonb_array_elements_text(
            case(
                (
                    Check.assignment_mode == AssignmentMode.MANUAL,
                    func.jsonb_build_array(Check.agent_id),
                ),
                else_=func.coalesce(
                    placed.op("->")(cast(Check.id, Text)), literal([], JSONB)
                ),
            )
        )
        .table_valued(column("agent_id", Text))
        .render_derived(name="run")
    )
    latest = (
        select(CheckResult.success, CheckResult.latency_ms, CheckResult.timestamp)
        .where(
            CheckResult.check_id == Check.id,
            CheckResult.agent_id == Agent.id,
            CheckResult.timestamp
            >= literal(utc_now(), DateTime(timezone=True))
            - func.make_interval(
                0,
                0,
                0,
                0,
                0,
                0,
                silent_after_seconds() + func.coalesce(Agent.clock_behind_seconds, 0),
            ),
        )
        .order_by(desc(CheckResult.timestamp))
        .limit(1)
        .correlate(Check, Agent)
        .lateral("latest_of_agent")
    )
    return (
        select(latest.c.success, latest.c.latency_ms, latest.c.timestamp)
        .select_from(run)
        .join(Agent, Agent.id == cast(run.c.agent_id, Uuid))
        .join(latest, true())
        .order_by(latest.c.success, desc(latest.c.timestamp))
        .limit(1)
        .correlate(Check)
        .lateral("current_result")
    )


def health_condition(
    current: LateralFromClause, status: CheckHealthStatus
) -> ColumnElement[bool]:
    """The checks of health `status`, on an outer join of `current_result()`."""
    if status == CheckHealthStatus.UP:
        return current.c.success.is_(True)
    if status == CheckHealthStatus.DOWN:
        return current.c.success.is_(False)
    return current.c.success.is_(None)
