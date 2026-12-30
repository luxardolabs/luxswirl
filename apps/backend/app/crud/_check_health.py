"""A check's health in SQL: its current result, and the predicate on it.

Statement builders shared by the check and check-result queries. Health follows
the rule its alerts are judged by (`CheckOutageCoreService`) within the silence
threshold (app.core.liveness): a check is down while any agent that runs it now
has a failing latest result, up when every one succeeds, and unknown when none
has a result within the threshold (it never reported, or has gone silent) or it
is disabled: nothing runs it, so its last result says nothing of now. A distribute
check whose agent has none is as its pool's newest result says. A heartbeat, which
no agent runs, is as its last result says until its deadline stores the next one.

A check that is up can be degraded besides (`slow_ms`): past its own `latency_warn_ms`
by the slowest of the latest results of the agents that run it, whichever of them the
current result is. Down or unknown, it is not. A heartbeat that is up is late (`late`)
while its call is due and still within its grace, and is drawn and counted as degraded.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Text,
    Uuid,
    and_,
    case,
    cast,
    column,
    desc,
    false,
    func,
    literal,
    null,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.selectable import LateralFromClause

from app.core.check_placement import Placement
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.liveness import (
    DEFAULT_CHECK_INTERVAL_SECONDS,
    DEFAULT_MISSED_INTERVALS,
    GRACE_SECONDS,
)
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import (
    AgentApprovalStatus,
    AssignmentMode,
    CheckHealthStatus,
    CheckType,
)
from app.models.heartbeat_model import Heartbeat


def _silent_after(
    interval: InstrumentedAttribute[int] | InstrumentedAttribute[int | None],
    default: int,
) -> ColumnElement[int]:
    """`app.core.liveness.silent_after`, in seconds, in SQL: an interval of 0,
    like none, reads as the default, as `interval or default` does, and the
    arithmetic is in bigint, so no stored interval overflows it."""
    return (
        cast(func.coalesce(func.nullif(interval, 0), default), BigInteger)
        * DEFAULT_MISSED_INTERVALS
        + GRACE_SECONDS
    )


def silent_after_seconds() -> ColumnElement[int]:
    """How long a check may go without a result before it is silent."""
    return _silent_after(Check.interval_seconds, DEFAULT_CHECK_INTERVAL_SECONDS)


def agent_reporting() -> ColumnElement[bool]:
    """The agents that report now: active, and `app.core.liveness.agent_live`."""
    return and_(
        Agent.approval_status == AgentApprovalStatus.ACTIVE,
        Agent.last_seen
        >= literal(utc_now(), DateTime(timezone=True))
        - func.make_interval(
            0,
            0,
            0,
            0,
            0,
            0,
            _silent_after(
                Agent.heartbeat_interval, settings.server.default_heartbeat_interval
            ),
        ),
    )


def current_result(
    placement: Placement, at: datetime | None = None
) -> LateralFromClause:
    """Each check's current result, joined on `true()`: of the latest results,
    within its silence threshold, of the agents that run it now, a failing one
    if there is any, else the newest; and where a distribute check's agent has
    none (the check has just moved to it), the newest of the rest of its pool.
    One index probe per check and agent. A check with none is silent or disabled,
    and its health unknown. The threshold runs back from `at`, now by default.

    A slow clock stamps its results old: its lag (`clock_behind_seconds`) widens
    the threshold for its own, and dates them among the others'.

    `slow_ms` is that slowest latency when it degrades the check, else null.

    A heartbeat's is on its own row, dated by its last result: it stands however
    long ago that was, and after retention dropped it.
    """
    # The agents that run the check first, a distribute check's one, then its
    # stand-ins.
    placed = literal(
        {
            str(check_id): [
                str(agent_id)
                for agent_id in [*running, *placement.stand_ins.get(check_id, ())]
            ]
            for check_id, running in placement.items()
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
        .table_valued(column("agent_id", Text), with_ordinality="place")
        .render_derived(name="run")
    )
    stand_in = and_(Check.assignment_mode == AssignmentMode.DISTRIBUTE, run.c.place > 1)
    behind = func.coalesce(Agent.clock_behind_seconds, 0)
    latest = (
        select(CheckResult.success, CheckResult.latency_ms, CheckResult.timestamp)
        .where(
            CheckResult.check_id == Check.id,
            CheckResult.agent_id == Agent.id,
            CheckResult.timestamp
            >= literal(at or utc_now(), DateTime(timezone=True))
            - func.make_interval(
                0,
                0,
                0,
                0,
                0,
                0,
                silent_after_seconds() + behind,
            ),
        )
        .order_by(desc(CheckResult.timestamp))
        .limit(1)
        .correlate(Check, Agent)
        .lateral("latest_of_agent")
    )
    # Of the agents that run it, or, where only stand-ins have a result, of the one
    # that speaks for it.
    slowest = func.coalesce(
        func.max(latest.c.latency_ms).filter(~stand_in).over(), latest.c.latency_ms
    )
    run_by_agents = (
        select(
            latest.c.success,
            latest.c.latency_ms,
            latest.c.timestamp,
            case(
                (and_(latest.c.success, slowest > Check.latency_warn_ms), slowest)
            ).label("slow_ms"),
            false().label("late"),
        )
        .select_from(run)
        .join(Agent, Agent.id == cast(run.c.agent_id, Uuid))
        .join(latest, true())
        .where(Check.enabled.is_(True), Check.check_type != CheckType.HEARTBEAT)
        .order_by(
            stand_in,
            # A failing result decides among the agents that run the check; of the
            # stand-ins only the newest speaks.
            case((~stand_in, latest.c.success)),
            desc(
                latest.c.timestamp + func.make_interval(0, 0, 0, 0, 0, 0, behind),
            ),
        )
        .limit(1)
        .correlate(Check)
    )
    called_by_a_job = (
        select(
            Heartbeat.last_success.label("success"),
            null().cast(CheckResult.latency_ms.type).label("latency_ms"),
            Heartbeat.last_result_at.label("timestamp"),
            null().cast(CheckResult.latency_ms.type).label("slow_ms"),
            and_(
                Heartbeat.last_success.is_(True),
                Heartbeat.due_at
                - func.make_interval(0, 0, 0, 0, 0, 0, Heartbeat.grace_seconds)
                < literal(at or utc_now(), DateTime(timezone=True)),
            ).label("late"),
        )
        .where(
            Heartbeat.check_id == Check.id,
            Heartbeat.last_success.is_not(None),
            Check.enabled.is_(True),
            Check.check_type == CheckType.HEARTBEAT,
        )
        .correlate(Check)
    )
    return union_all(run_by_agents, called_by_a_job).lateral("current_result")


def degraded_condition(current: LateralFromClause) -> ColumnElement[bool]:
    """The checks that are up and degraded, a late heartbeat among them."""
    return or_(current.c.slow_ms.is_not(None), current.c.late.is_(True))


def health_condition(
    current: LateralFromClause, status: CheckHealthStatus
) -> ColumnElement[bool]:
    """The checks of health `status`, on an outer join of `current_result()`."""
    if status == CheckHealthStatus.UP:
        return current.c.success.is_(True)
    if status == CheckHealthStatus.DOWN:
        return current.c.success.is_(False)
    return current.c.success.is_(None)
