"""
Heartbeat schemas - a check whose job calls the server, as people make and read it.
"""

from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from app.core.heartbeat_schedule import (
    MAX_LINE_LENGTH,
    MAX_LINES,
    JobSchedule,
    tidy_line,
)
from app.models.enum_model import CheckHealthStatus, HeartbeatScheduleType
from app.schemas.base_schema import CheckTagList, DisplayName, PlainText, StorableText
from app.schemas.heartbeat_activity_schema import (
    MAX_RUN_HELP,
    MAX_RUN_SECONDS,
    MIN_RUN_SECONDS,
    MUST_HELP,
    MUST_NOT_HELP,
    UNUSUAL_HELP,
    Keywords,
)
from app.schemas.maintenance_window_schema import TimeZoneName
from app.schemas.paginated_response_schema import PaginatedResponse

MIN_PERIOD_SECONDS = 60
# 31 days: a job that runs monthly.
MAX_PERIOD_SECONDS = 31 * 86_400
MIN_GRACE_SECONDS = 60
MAX_GRACE_SECONDS = 7 * 86_400
DEFAULT_GRACE_SECONDS = 3_600

_REQUIRED = (
    "display_name",
    "period_seconds",
    "grace_seconds",
    "enabled",
    "tell_unusual_runs",
)


ScheduleLine = Annotated[
    PlainText,
    Field(min_length=1, max_length=MAX_LINE_LENGTH),
    BeforeValidator(lambda line: tidy_line(line) if isinstance(line, str) else line),
]


class HeartbeatSchedule(BaseModel):
    """The times a job runs at, as its cron or its systemd timer has them. Whether its
    lines can be read is the core service's to judge, whose refusal says why."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    type: HeartbeatScheduleType = Field(
        ...,
        description="Whose rules the lines are read by: `cron`, where a date and a "
        "weekday given together mean either, or `on_calendar`, a systemd timer's "
        "OnCalendar, where they mean both",
    )
    lines: list[ScheduleLine] = Field(
        ...,
        min_length=1,
        max_length=MAX_LINES,
        description='One cron line of five fields, `["0 2 * * *"]` or `["@daily"]`, or '
        'each OnCalendar line of the timer, `["Mon..Fri 02:00", "Sat 04:00"]`',
    )
    time_zone: TimeZoneName = Field(
        "UTC",
        description="The time zone of the machine the job runs on, an IANA name such as "
        "Europe/London; an OnCalendar line that ends in one of its own is read in that",
    )

    def times(self) -> JobSchedule:
        """What says when it comes."""
        return JobSchedule(self.type, tuple(self.lines), self.time_zone)


class HeartbeatScheduleResponse(BaseModel):
    """The times a job runs at, as stored."""

    type: HeartbeatScheduleType
    lines: list[str]
    time_zone: str


class HeartbeatSchedulePreview(BaseModel):
    """When a schedule comes next."""

    next_times: list[datetime] = Field(
        ...,
        description="Its next five times, or as many as it has, each with the offset of "
        "its line's time zone then",
    )


class HeartbeatCreate(BaseModel):
    """A new heartbeat."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    display_name: DisplayName = Field(
        ..., min_length=1, max_length=255, description="What the job is"
    )
    period_seconds: int | None = Field(
        None,
        ge=MIN_PERIOD_SECONDS,
        le=MAX_PERIOD_SECONDS,
        description="How often the job runs, in seconds, counted from its last call: "
        "86400 for once a day. This or `schedule`",
    )
    schedule: HeartbeatSchedule | None = Field(
        None,
        description="The times the job runs at, in place of `period_seconds`: a run at "
        "another time never moves the next deadline",
    )
    grace_seconds: int = Field(
        DEFAULT_GRACE_SECONDS,
        ge=MIN_GRACE_SECONDS,
        le=MAX_GRACE_SECONDS,
        description="How late its call may be, in seconds, before the check is down: "
        "more than the time the job takes varies by",
    )
    description: StorableText | None = Field(None, max_length=1000)
    tags: CheckTagList | None = None
    enabled: bool = True
    depends_on_check_id: UUID | None = Field(
        None,
        description="Id of the check the job's host, or what the job needs, is watched "
        "by: a call missed while it, or a check above it, was down tells nobody. What "
        "the job itself reports as failed is told all the same",
    )
    max_run_seconds: int | None = Field(
        None, ge=MIN_RUN_SECONDS, le=MAX_RUN_SECONDS, description=MAX_RUN_HELP
    )
    tell_unusual_runs: bool = Field(False, description=UNUSUAL_HELP)
    must_contain: Keywords | None = Field(None, description=MUST_HELP)
    must_not_contain: Keywords | None = Field(None, description=MUST_NOT_HELP)


class HeartbeatUpdate(BaseModel):
    """What to change of a heartbeat: only the fields sent."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    display_name: DisplayName | None = Field(None, min_length=1, max_length=255)
    period_seconds: int | None = Field(
        None,
        ge=MIN_PERIOD_SECONDS,
        le=MAX_PERIOD_SECONDS,
        description="How often the job runs. It ends a schedule",
    )
    schedule: HeartbeatSchedule | None = Field(
        None, description="The times the job runs at. It ends a period"
    )
    grace_seconds: int | None = Field(None, ge=MIN_GRACE_SECONDS, le=MAX_GRACE_SECONDS)
    description: StorableText | None = Field(None, max_length=1000)
    tags: CheckTagList | None = None
    enabled: bool | None = None
    depends_on_check_id: UUID | None = Field(
        None, description="As in a new heartbeat; null for none"
    )
    max_run_seconds: int | None = Field(
        None, ge=MIN_RUN_SECONDS, le=MAX_RUN_SECONDS, description=MAX_RUN_HELP
    )
    tell_unusual_runs: bool | None = Field(None, description=UNUSUAL_HELP)
    must_contain: Keywords | None = Field(None, description=MUST_HELP)
    must_not_contain: Keywords | None = Field(None, description=MUST_NOT_HELP)

    @model_validator(mode="after")
    def _required_not_cleared(self) -> Self:
        cleared = [
            field
            for field in _REQUIRED
            if field in self.model_fields_set
            and getattr(self, field) is None
            # A schedule takes the period's place.
            and not (field == "period_seconds" and self.schedule)
        ]
        if cleared:
            raise ValueError(f"These fields cannot be null: {', '.join(cleared)}")
        return self


class HeartbeatResponse(BaseModel):
    """A heartbeat and how it stands."""

    id: UUID = Field(
        ...,
        description="The check's id: its results, history, summary, "
        "alerts and status page items are read and set by it",
    )
    display_name: str
    description: str | None
    period_seconds: int = Field(
        ...,
        description="How often the job runs. With a `schedule`, the longest its next "
        "runs are apart, 31 days at most",
    )
    schedule: HeartbeatScheduleResponse | None = Field(
        None, description="The times the job runs at; null when it runs every so often"
    )
    next_times: list[datetime] = Field(
        default_factory=list,
        description="The next five times of its schedule, in its time zone; none when it "
        "runs every so often",
    )
    grace_seconds: int
    tags: list[str]
    enabled: bool
    depends_on_check_id: UUID | None = Field(
        None, description="The check it depends on; null for none"
    )
    ping_path: str | None = Field(
        None,
        description="Where on this server the job sends a POST when it ends well, and "
        "`/fail` after it when it does not. `/start`, `/log` and `/<exit status>` say "
        "more. It is a credential: null for a viewer",
    )
    last_call_at: datetime | None = Field(
        None,
        description="When the job last said that a run ended, well or not: a start and a "
        "note are kept with its calls alone",
    )
    last_output: str | None = Field(
        None,
        description="The end of what the job sent as it last failed, in its own words, "
        "while it is down for that. Null for a viewer",
    )
    due_at: datetime = Field(
        ...,
        description="When the next call is missed, its grace included. In the year 9000 "
        "for a schedule with no time left",
    )
    latest_status: CheckHealthStatus
    late: bool = Field(
        False,
        description="Whether, up so far, its call is due and still within its grace",
    )
    max_run_seconds: int | None = Field(None, description=MAX_RUN_HELP)
    tell_unusual_runs: bool = Field(False, description=UNUSUAL_HELP)
    must_contain: list[str] = Field(default_factory=list, description=MUST_HELP)
    must_not_contain: list[str] = Field(default_factory=list, description=MUST_NOT_HELP)
    running_since: datetime | None = Field(
        None, description="When the run going on began, for a job that says so"
    )
    last_run_seconds: float | None = Field(
        None, description="How long the last run took that said when it started"
    )
    success_rate_24h: float | None = None
    created_at: datetime
    updated_at: datetime


class HeartbeatPage(PaginatedResponse[HeartbeatResponse]):
    """One page of heartbeats."""
