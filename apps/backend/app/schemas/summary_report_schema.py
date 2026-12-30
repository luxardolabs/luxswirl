"""
Pydantic schemas for summary reports: every check and job, how it did over the last week
or month, sent by email.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.core.display_settings import current_display_settings
from app.models.enum_model import (
    CheckType,
    NotificationStatus,
    ReportedState,
    ReportFrequency,
    ReportScope,
    Weekday,
)
from app.notifications.ready_mail import ReadyMail
from app.schemas.base_schema import MAX_TAGS, DisplayName, Tag
from app.schemas.maintenance_window_schema import TimeOfDay, TimeZoneName

# The most reports an install has.
MAX_REPORTS = 50
# The most checks a report lists, and names under each thing to see to.
MAX_LISTED = 100
MAX_NAMED = 25

ReportName = Annotated[DisplayName, Field(min_length=1, max_length=255)]
ReportTags = Annotated[
    list[Annotated[Tag, Field(min_length=1)]],
    Field(max_length=MAX_TAGS),
    AfterValidator(lambda tags: list(dict.fromkeys(tags))),
]
MonthDay = Annotated[int, Field(ge=1, le=31)]

# Fields a change may set and never clear.
_REQUIRED = (
    "name",
    "is_enabled",
    "frequency",
    "send_time",
    "time_zone",
    "tags",
    "notification_provider_id",
)


# ── The report as it is set up ───────────────────────────────────────────────


class SummaryReportCreate(BaseModel):
    """A new summary report.

    It is about every check, or those with one of `tags`, or those on a status page.
    Which fields go together is `require_whole`'s to say.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: ReportName = Field(description="In the subject of each mail")
    is_enabled: bool = Field(
        False, description="Whether it goes out by itself; off until you turn it on"
    )
    frequency: ReportFrequency = ReportFrequency.WEEKLY
    weekday: Weekday | None = Field(
        None, description="Weekly: the day it goes out, Monday if left out"
    )
    month_day: MonthDay | None = Field(
        None,
        description="Monthly: the day it goes out, the 1st if left out; the last day of "
        "a month that is shorter",
    )
    send_time: TimeOfDay = Field(
        "08:00", description="When on that day, HH:MM in time_zone"
    )
    time_zone: TimeZoneName = Field(
        default_factory=lambda: current_display_settings().timezone,
        description="IANA time zone its times are read and written in; the server's "
        "display time zone if left out",
    )
    tags: ReportTags = Field(
        default_factory=list,
        description="Only checks that have one of these tags, or whose agent has",
    )
    status_page_id: UUID | None = Field(
        None, description="Only the checks this status page shows, in place of tags"
    )
    notification_provider_id: UUID = Field(
        description="The email provider it goes out through, to that provider's recipients"
    )

    @property
    def scope(self) -> ReportScope:
        """Which checks it is about."""
        if self.status_page_id is not None:
            return ReportScope.STATUS_PAGE
        return ReportScope.TAGS if self.tags else ReportScope.ALL

    def require_whole(self) -> None:
        """Refuse fields that make no report together.

        Raises:
            ValueError: Which do not go together.
        """
        if self.frequency == ReportFrequency.WEEKLY and self.month_day is not None:
            raise ValueError("A weekly report takes a weekday, not a month_day")
        if self.frequency == ReportFrequency.MONTHLY and self.weekday is not None:
            raise ValueError("A monthly report takes a month_day, not a weekday")
        if self.tags and self.status_page_id is not None:
            raise ValueError("Choose tags or a status page, not both")


class SummaryReportUpdate(BaseModel):
    """A change to a summary report: the fields sent; a field left out is unchanged.
    `tags` is replaced whole."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: ReportName | None = None
    is_enabled: bool | None = None
    frequency: ReportFrequency | None = None
    weekday: Weekday | None = None
    month_day: MonthDay | None = None
    send_time: TimeOfDay | None = None
    time_zone: TimeZoneName | None = None
    tags: ReportTags | None = None
    status_page_id: UUID | None = None
    notification_provider_id: UUID | None = None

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


class SummaryReportSendResponse(BaseModel):
    """One report made, and how its delivery went."""

    id: UUID = Field(description="In the mail's Message-ID too")
    report_id: UUID
    due_at: datetime | None = Field(
        description="The moment it was due; null when somebody asked for it"
    )
    asked_by: str | None = Field(description="Who asked for it; null when it was due")
    made_at: datetime
    status: NotificationStatus = Field(
        description="pending, sending or retrying while it is on its way; then sent, "
        "failed, or suppressed when the report was switched off meanwhile"
    )
    attempts: int
    ended_at: datetime | None
    error: str | None = Field(description="Why the last attempt failed")


class SummaryReportResponse(BaseModel):
    """A summary report, when it is next due, and how the last one went."""

    id: UUID
    name: str
    is_enabled: bool
    frequency: ReportFrequency
    weekday: Weekday | None
    month_day: int | None
    send_time: str
    time_zone: str
    scope: ReportScope
    tags: list[str]
    status_page_id: UUID | None = Field(
        description="Null with scope status_page when the page was deleted"
    )
    notification_provider_id: UUID | None = Field(
        description="Null when the provider was deleted"
    )
    next_due_at: datetime | None = Field(description="Null while it is off")
    trouble: str | None = Field(
        description="What keeps it from arriving, or kept the last one; null when "
        "nothing does. The Alerting page shows it too, for one that is on"
    )
    last_send: SummaryReportSendResponse | None
    created_by: str | None
    created_at: datetime
    updated_at: datetime


class SummaryReportList(BaseModel):
    """Every summary report, by name: at most 50."""

    items: list[SummaryReportResponse]


@dataclass(frozen=True)
class ClaimedReport:
    """One to send, with all that its attempt needs, read while its claim was open."""

    send_id: UUID
    attempt: int
    provider_id: UUID
    config: dict[str, Any]
    mail: ReadyMail


# ── What one says ────────────────────────────────────────────────────────────


class ReportedPeriod(BaseModel):
    """How a check, or all of them, did over a period."""

    uptime_percent: float | None = Field(description="Null with no result")
    outages: int
    downtime_seconds: int


class ReportedCheck(BaseModel):
    """One check's line."""

    check_id: UUID
    name: str
    check_type: CheckType
    state: ReportedState
    period: ReportedPeriod
    before: ReportedPeriod | None = Field(
        description="The same length of time before it; null when it is not known"
    )


class NamedForALook(BaseModel):
    """A check a person should see to, and why."""

    check_id: UUID
    name: str
    says: str


class NeedsALook(BaseModel):
    """The checks with one thing to see to. `checks` names at most 25 of `count`."""

    title: str
    count: int
    checks: list[NamedForALook]

    @property
    def unnamed(self) -> int:
        """How many more there are than it names."""
        return self.count - len(self.checks)


class ReportContent(BaseModel):
    """What a report says, written as a viewer reads it: nobody knows who reads a mail."""

    name: str
    about: str = Field(description="Which checks it is about, in words")
    frequency: ReportFrequency
    time_zone: str
    made_at: datetime
    since: datetime
    before_since: datetime
    headline: str = Field(description="How things stand, in a few words")
    states: dict[ReportedState, int]
    total: int
    needs_a_look: list[NeedsALook]
    overall: ReportedPeriod
    overall_before: ReportedPeriod | None
    checks: list[ReportedCheck] = Field(
        description="At most 100, the worst first; `total` counts them all"
    )
    outages_known_since: datetime = Field(
        description="Since when outages and time down are counted; later than `since` "
        "where the results they are read from are no longer kept"
    )

    @property
    def unlisted(self) -> int:
        """How many checks the list leaves out."""
        return self.total - len(self.checks)


class SummaryReportText(BaseModel):
    """A report as its mail says it."""

    subject: str
    text: str
    html: str = Field(description="The mail's HTML part, which says the same")
    content: ReportContent


class SummaryReportRead(BaseModel):
    """The last report made: what it said, and how its delivery went."""

    send: SummaryReportSendResponse
    report: SummaryReportText
