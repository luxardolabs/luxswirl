"""When a heartbeat's next call is due: the one place that says it."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationException
from app.core.heartbeat_schedule import JobSchedule
from app.crud.heartbeat_activity_crud import HeartbeatActivityCRUD
from app.crud.heartbeat_crud import DEFAULT_PERIOD_SECONDS, HeartbeatCRUD
from app.models.check_model import Check
from app.models.enum_model import HeartbeatScheduleType
from app.models.heartbeat_model import Heartbeat
from app.schemas.heartbeat_schema import HeartbeatCreate, HeartbeatSchedule
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.heartbeat")

ONE_OF_THEM = "Give period_seconds or schedule, one of the two"
# When the next call of a schedule with no time left is due: at no time that comes.
NEVER_DUE = datetime(9000, 1, 1, tzinfo=UTC)
# How early a call may be and still be the one for its time: a job's clock a moment
# ahead of the server's, and a job that ends as it starts.
_EARLY = timedelta(seconds=5)


def require_schedule(schedule: HeartbeatSchedule, now: datetime) -> JobSchedule:
    """The times of a schedule that is to be saved.

    Raises:
        ValidationException: A line cannot be read, and why, or it never comes again, or
            comes more than once a minute.
    """
    times = schedule.times()
    try:
        times.require_comes(now)
    except ValueError as e:
        raise ValidationException(str(e)) from None
    return times


def require_when(data: HeartbeatCreate, now: datetime) -> None:
    """Hold what a new heartbeat, or one a group is to make, says of when its job runs to
    one of the two there are.

    Raises:
        ValidationException: It has no period or schedule, or both, or its schedule is
            refused (`require_schedule`).
    """
    if (data.period_seconds is None) == (data.schedule is None):
        raise ValidationException(ONE_OF_THEM)
    if data.schedule is not None:
        require_schedule(data.schedule, now)


def runs_every(check: Check) -> int:
    """How often the job runs, in seconds."""
    return check.interval_seconds or DEFAULT_PERIOD_SECONDS


def schedule_of(heartbeat: Heartbeat) -> JobSchedule | None:
    """The times its job runs at; None for one that runs every so often."""
    stored = heartbeat.schedule
    if stored is None:
        return None
    return JobSchedule(
        HeartbeatScheduleType(stored["type"]),
        tuple(stored["lines"]),
        stored["time_zone"],
    )


def next_due(heartbeat: Heartbeat, after: datetime) -> datetime:
    """When the first call after one at `after` is due, its grace not counted. Its check
    is in the session already."""
    schedule = schedule_of(heartbeat)
    if schedule is not None:
        try:
            return schedule.after(after + _EARLY) or NEVER_DUE
        except ValueError:
            # A time zone this server no longer knows. The job is still watched.
            logger.exception(
                "A heartbeat's schedule cannot be read: it is waited for by the longest "
                "time between its runs",
                extra={"check_id": str(heartbeat.check_id)},
            )
    return after + timedelta(seconds=runs_every(heartbeat.check))


def next_times(heartbeat: Heartbeat, now: datetime) -> list[datetime]:
    """The next times of its schedule, in its time zone; none when it has no schedule,
    or one that cannot be read."""
    schedule = schedule_of(heartbeat)
    try:
        return [] if schedule is None else schedule.times(now)
    except ValueError:
        return []


def deadline(heartbeat: Heartbeat, after: datetime) -> datetime:
    """When the first call after one at `after` is missed."""
    return next_due(heartbeat, after) + timedelta(seconds=heartbeat.grace_seconds)


def after_a_miss(heartbeat: Heartbeat, now: datetime) -> datetime:
    """When the call after one missed by `now` is missed in its turn: a period on, or,
    by a schedule, each time of it once, however long its grace is."""
    if heartbeat.schedule is None:
        return next_due(heartbeat, now)
    return deadline(heartbeat, now - timedelta(seconds=heartbeat.grace_seconds))


async def wait_afresh(
    db: AsyncSession, check_ids: Sequence[UUID], now: datetime
) -> None:
    """Wait from `now` for those of `check_ids` that are disabled heartbeats, about to
    be enabled (`HeartbeatCRUD.wait_afresh`), a scheduled one for its next time, and give
    up on the runs they had going on."""
    await HeartbeatActivityCRUD.lose_of_disabled(db, check_ids)
    await HeartbeatCRUD.wait_afresh(db, check_ids, now)
    for heartbeat in await HeartbeatCRUD.disabled_on_a_schedule(db, check_ids):
        await HeartbeatCRUD.move_deadline(
            db, heartbeat.check_id, deadline(heartbeat, now)
        )
