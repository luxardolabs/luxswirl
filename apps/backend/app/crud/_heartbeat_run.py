"""What a run going on says of its heartbeat, in SQL: predicates that the queries for
heartbeats, for their calls and runs and for a check's health share."""

from datetime import datetime

from sqlalchemy import DateTime, and_, func, literal, select
from sqlalchemy.sql import ColumnElement

from app.models.enum_model import HeartbeatRunState
from app.models.heartbeat_model import Heartbeat
from app.models.heartbeat_run_model import HeartbeatRun

GOING_ON = HeartbeatRun.state == HeartbeatRunState.RUNNING


def within_its_run(now: datetime) -> ColumnElement[bool]:
    """Whether a heartbeat's call is waited for past its deadline: a run that began
    before that, and since its last call, is still within the limit for one run. Once
    another run has ended, one that began before it speaks for no later call."""
    return (
        select(HeartbeatRun.id)
        .where(
            HeartbeatRun.check_id == Heartbeat.check_id,
            GOING_ON,
            HeartbeatRun.overran_at.is_(None),
            HeartbeatRun.ends_by >= now,
            HeartbeatRun.started_at <= Heartbeat.due_at,
            HeartbeatRun.started_at >= Heartbeat.waiting_since,
        )
        .correlate(Heartbeat)
        .exists()
    )


def is_late(now: datetime) -> ColumnElement[bool]:
    """Whether a heartbeat, up so far, is late: its call is due, still within its grace,
    and no run is going on that began since its last one. A job that is started by a
    schedule is due as it starts, and is late only when it has not. `Heartbeat.is_late`
    is the same of a row that is read."""
    running = (
        select(HeartbeatRun.id)
        .where(
            HeartbeatRun.check_id == Heartbeat.check_id,
            GOING_ON,
            HeartbeatRun.started_at >= Heartbeat.waiting_since,
        )
        .correlate(Heartbeat)
        .exists()
    )
    grace = func.make_interval(0, 0, 0, 0, 0, 0, Heartbeat.grace_seconds)
    return and_(
        Heartbeat.last_success.is_(True),
        Heartbeat.due_at - grace < literal(now, DateTime(timezone=True)),
        ~running,
    )
