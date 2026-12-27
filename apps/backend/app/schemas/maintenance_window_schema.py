"""
Pydantic schemas for maintenance windows: planned work, while which notifications about
what a window covers are held.
"""

from datetime import datetime, timedelta
from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from app.core.display_settings import current_display_settings
from app.core.maintenance_schedule import (
    MAX_ONCE,
    MAX_WEEKLY_MINUTES,
    in_week_order,
    read_time_zone,
)
from app.models.enum_model import (
    MaintenanceWindowKind,
    MaintenanceWindowState,
    Weekday,
)
from app.schemas.base_schema import MAX_TAGS, PlainText, Tag
from app.schemas.paginated_response_schema import PaginatedResponse

# The most checks, and agents, one window names. Tags and agents reach any number.
MAX_NAMED = 1000


def _known_zone(name: str) -> str:
    read_time_zone(name)
    return name


def _once_each[T](values: list[T]) -> list[T]:
    return list(dict.fromkeys(values))


TimeZoneName = Annotated[
    PlainText, Field(min_length=1, max_length=64), AfterValidator(_known_zone)
]
"""An IANA time zone, such as Europe/London."""

TimeOfDay = Annotated[PlainText, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
"""A time of day, HH:MM on a 24-hour clock."""

Days = Annotated[
    list[Weekday],
    Field(min_length=1, max_length=14),
    AfterValidator(lambda days: list(in_week_order(days))),
]

NamedIds = Annotated[
    list[UUID], Field(max_length=MAX_NAMED), AfterValidator(_once_each)
]
WindowTags = Annotated[
    list[Annotated[Tag, Field(min_length=1)]],
    Field(max_length=MAX_TAGS),
    AfterValidator(_once_each),
]
WindowName = Annotated[PlainText, Field(min_length=1, max_length=255)]
PublicText = Annotated[PlainText, Field(min_length=1, max_length=500)]
WeeklyMinutes = Annotated[int, Field(ge=1, le=MAX_WEEKLY_MINUTES)]

# What only a one-off window has, and only a weekly one.
_ONCE_ONLY = ("starts_at", "ends_at")
_WEEKLY_ONLY = ("days", "start_time")
SCHEDULE_FIELDS = ("kind", *_ONCE_ONLY, *_WEEKLY_ONLY, "duration_minutes", "time_zone")
# Fields a change may set and never clear.
_REQUIRED = (
    "name",
    "kind",
    "time_zone",
    "tags",
    "agent_ids",
    "check_ids",
    "include_dependents",
    "show_on_status_pages",
)


class MaintenanceWindowCreate(BaseModel):
    """A new maintenance window.

    A one-off one (`kind` once) opens at `starts_at`, now when left out, until `ends_at`
    or for `duration_minutes`. A weekly one opens on each of its `days` at `start_time`
    in `time_zone`, for `duration_minutes`. What the fields must be together is
    `require_whole`'s to say, in words the refusal of a body has no room for.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: WindowName = Field(
        description="Shown wherever a notification it held is: maintenance: <name>"
    )
    kind: MaintenanceWindowKind = MaintenanceWindowKind.ONCE
    starts_at: AwareDatetime | None = Field(
        None, description="One-off: when it opens, with its UTC offset; now if left out"
    )
    ends_at: AwareDatetime | None = Field(
        None, description="One-off: when it closes, at most 31 days after it opens"
    )
    days: Days | None = Field(None, description="Weekly: the days it opens on")
    start_time: TimeOfDay | None = Field(
        None, description="Weekly: when it opens on them, HH:MM in time_zone"
    )
    duration_minutes: WeeklyMinutes | None = Field(
        None,
        description="How long it stays open; for a one-off window, in place of ends_at",
    )
    time_zone: TimeZoneName = Field(
        default_factory=lambda: current_display_settings().timezone,
        description="IANA time zone its times are read and shown in; the server's "
        "display time zone if left out",
    )
    tags: WindowTags = Field(
        default_factory=list,
        description="Covers each check and each agent with any of these",
    )
    agent_ids: NamedIds = Field(
        default_factory=list,
        description="Covers these agents, and what each of them runs",
    )
    check_ids: NamedIds = Field(default_factory=list, description="Covers these checks")
    include_dependents: bool = Field(
        False,
        description="Covers whatever depends on a covered check too, at any distance",
    )
    show_on_status_pages: bool = Field(
        False,
        description="Say so, by public_text and its times alone, on each status page "
        "that shows a check it covers",
    )
    public_text: PublicText | None = Field(
        None, description="What the status pages say; anyone may read it"
    )

    def require_whole(self) -> None:
        """Refuse fields that make no window together.

        Raises:
            ValueError: Which are missing, or are the other kind's.
        """
        if self.kind == MaintenanceWindowKind.WEEKLY:
            self._refuse(_ONCE_ONLY, "A weekly window takes days and a start_time")
            if not (self.days and self.start_time and self.duration_minutes):
                raise ValueError(
                    "A weekly window needs its days, a start_time and duration_minutes"
                )
        else:
            self._refuse(_WEEKLY_ONLY, "A one-off window takes starts_at")
            if (self.ends_at is None) == (self.duration_minutes is None):
                raise ValueError(
                    "A one-off window takes either ends_at or duration_minutes"
                )
        if not (self.tags or self.agent_ids or self.check_ids):
            raise ValueError("Choose what it covers: tags, agent_ids or check_ids")
        if self.show_on_status_pages and self.public_text is None:
            raise ValueError("A window shown on status pages needs its public_text")

    def _refuse(self, fields: tuple[str, ...], instead: str) -> None:
        sent = [name for name in fields if getattr(self, name) is not None]
        if sent:
            raise ValueError(f"{instead}, not {' or '.join(sent)}")

    def once(self, now: datetime) -> tuple[datetime, datetime]:
        """When a one-off window opens and closes, one with no start opening `now`.

        Raises:
            ValueError: It closes before it opens, or stays open too long.
        """
        starts_at = self.starts_at or now
        # Far enough out, a time zone or a duration takes it past what a date holds.
        if abs(starts_at - now) > timedelta(days=5 * 366):
            raise ValueError("starts_at is more than 5 years away")
        ends_at = self.ends_at or starts_at + timedelta(
            minutes=self.duration_minutes or 0
        )
        if ends_at <= starts_at:
            raise ValueError("ends_at must be after starts_at")
        if ends_at - starts_at > MAX_ONCE:
            raise ValueError(f"A window stays open for at most {MAX_ONCE.days} days")
        return starts_at, ends_at


class MaintenanceWindowUpdate(BaseModel):
    """A change to a maintenance window: the fields sent; a field left out is
    unchanged. `tags`, `agent_ids` and `check_ids` are each replaced whole."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: WindowName | None = None
    kind: MaintenanceWindowKind | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    days: Days | None = None
    start_time: TimeOfDay | None = None
    duration_minutes: WeeklyMinutes | None = None
    time_zone: TimeZoneName | None = None
    tags: WindowTags | None = None
    agent_ids: NamedIds | None = None
    check_ids: NamedIds | None = None
    include_dependents: bool | None = None
    show_on_status_pages: bool | None = None
    public_text: PublicText | None = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> Self:
        cleared = [
            name
            for name in _REQUIRED
            if name in self.model_fields_set and getattr(self, name) is None
        ]
        if cleared:
            raise ValueError(f"These fields cannot be null: {', '.join(cleared)}")
        return self


class CoveredNow(BaseModel):
    """How much a window covers as the fleet is now, whether it is open or not."""

    checks: int = Field(description="Enabled checks whose notifications it holds")
    checks_in_part: int = Field(
        description="Enabled checks that run on several agents, of which it covers some: "
        "the others' failures are told"
    )
    agents: int


class MaintenanceWindowResponse(BaseModel):
    """A maintenance window, where it stands, and how much it covers now."""

    id: UUID
    name: str
    kind: MaintenanceWindowKind
    state: MaintenanceWindowState
    opens_at: datetime | None = Field(
        description="When it opened, if it is open; when it opens next, if it does"
    )
    closes_at: datetime | None = Field(description="When that opening ends")
    starts_at: datetime | None
    ends_at: datetime | None
    days: list[Weekday]
    start_time: str | None
    duration_minutes: int | None
    time_zone: str
    tags: list[str]
    agent_ids: list[UUID]
    check_ids: list[UUID]
    include_dependents: bool
    covers_now: CoveredNow
    show_on_status_pages: bool
    public_text: str | None
    created_by: str | None
    created_at: datetime
    updated_at: datetime


class MaintenanceWindowPage(PaginatedResponse[MaintenanceWindowResponse]):
    """One page of windows: those open first, then by when each opens next, then those
    that are over."""


class PublicMaintenance(BaseModel):
    """What a status page says of a window."""

    text: str
    opens_at: datetime
    closes_at: datetime
    is_open: bool


class CheckMaintenance(BaseModel):
    """What a page says of a check a window covers now."""

    name: str
    until: datetime
    # It covers some of the agents that run the check, and not the others.
    in_part: bool = False
