"""Pydantic schemas for the checks whose outages repeat on a schedule."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.core.recurrence import MIN_REPEATS
from app.models.enum_model import CheckType
from app.schemas.maintenance_window_schema import TimeZoneName

# How far back the outages are read: a weekly schedule shows from four weeks on.
MAX_RECURRENCE_DAYS = 31
# The most checks one answer names.
MAX_RECURRING = 200


class RecurringOutagesQuery(BaseModel):
    """Which outages are looked at, and on whose clock."""

    days: int = Field(
        7,
        ge=1,
        le=MAX_RECURRENCE_DAYS,
        description="How many days back outages are read. A schedule shows once it has "
        f"repeated {MIN_REPEATS} times: ask for 31 to find a weekly one",
    )
    time_zone: TimeZoneName | None = Field(
        None,
        description="IANA name of the time zone whose clock the times are told by; the "
        "server's display time zone when left out",
    )


class RecurringOutage(BaseModel):
    """A check whose outages repeat, and the schedule they keep."""

    check_id: UUID
    check_name: str
    check_type: CheckType
    schedule: str = Field(description="In words: every 12 h at 06:11 and 18:11")
    period_minutes: int
    times: list[str] = Field(
        description="When they begin, HH:MM (a weekly one's with its day), by the clock "
        "of `time_zone`: the earliest a run of the check found it down. Empty for a "
        "period that keeps no time of day"
    )
    time_zone: str | None = Field(
        description="The zone of `schedule` and `times`: the one asked for, or UTC when "
        "only that clock keeps the schedule. Null with no `times`"
    )
    outages: int = Field(description="How many began on the schedule")
    missed: int = Field(
        description="How many times since the first one was due and did not come, the "
        "weekends of a daily one that comes on working days alone among them"
    )
    other_outages: int = Field(description="How many began at other times")
    typical_duration_seconds: int | None = Field(
        description="The median of those on the schedule that ended"
    )
    first_started_at: datetime
    last_started_at: datetime


class RecurringOutages(BaseModel):
    """The checks whose outages repeat on a schedule, the ones with the most first."""

    since: datetime = Field(
        description="Since when outages were read: later than asked when there were more "
        "than one answer is made from, or than could be read in time"
    )
    time_zone: str = Field(description="The zone asked for, or the server's own")
    count: int = Field(description="How many there are; `checks` holds at most 200")
    checks: list[RecurringOutage]
