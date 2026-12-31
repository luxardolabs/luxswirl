"""Whether alerting works, in one answer: who would be told, what would not be, and
what is wrong. The Alerting page and the API show the same."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enum_model import AlertingFinding, StarterAlert
from app.schemas.admin_alert_schema import MAX_PROVIDERS
from app.schemas.outside_watch_schema import OutsideWatchState
from app.schemas.platform_health_schema import PlatformProblemShown
from app.schemas.server_watch_schema import WatchingAgent

# The most of anything an answer names; its count beside it counts them all.
MAX_NAMED = 100
# How far back the counts and the noisiest checks are read.
COUNTED_DAYS = 7
MAX_NOISIEST = 5


class ProviderHealth(BaseModel):
    """How a provider's sends went last."""

    provider_id: UUID
    provider_name: str
    is_enabled: bool
    last_received_at: datetime | None = Field(
        None, description="When somebody last received something through it"
    )
    last_test_at: datetime | None = None
    last_test_error: str | None = Field(None, description="Null when it was sent")
    failing: str | None = Field(
        None, description="That its last sends failed, and why; null when they did not"
    )
    failing_since: datetime | None = None


class NamedCheck(BaseModel):
    check_id: UUID
    check_name: str


class NoisyCheck(NamedCheck):
    """A check many notifications were about."""

    notifications: int


class NamedAlert(BaseModel):
    alert_id: UUID
    alert_name: str
    is_platform: bool = Field(False, description="About LuxSwirl itself, no check")


class ActiveSnooze(BaseModel):
    """An alert held back for one check."""

    alert_id: UUID
    alert_name: str
    check_id: UUID
    check_name: str
    snoozed_until: datetime


class OpenWindow(BaseModel):
    """A maintenance window open now."""

    window_id: UUID
    name: str
    closes_at: datetime | None
    checks: int


class AcceptableFinding(BaseModel):
    """A finding that may be a choice."""

    finding: AlertingFinding
    says: str
    checks: int | None = Field(
        None,
        description="How many checks it is about, for `expected_count`; null for a "
        "missing alert",
    )


class AcceptedFindingShown(AcceptableFinding):
    """One left as it is on purpose."""

    accepted_by: str
    accepted_at: datetime


class Coverage(BaseModel):
    """The checks no alert that would tell of an outage covers, by name: those left out
    on purpose, by such an alert's own tag, apart."""

    uncovered: list[NamedCheck]
    left_out: list[NamedCheck]


class Choices(BaseModel):
    """What of the findings that may be a choice is accepted, and what is left to see
    to, the missing alerts among it."""

    accepted: list[AcceptedFindingShown]
    open: list[AcceptableFinding]
    missing: list[StarterAlert]


class FindingAccept(BaseModel):
    """Leave a finding as it is."""

    model_config = ConfigDict(extra="forbid")

    expected_count: int | None = Field(
        None,
        ge=1,
        description="For uncovered_checks, and needed there: how many were read. "
        "Refused with nothing done when it is another number by now",
    )


class AlertingHealth(BaseModel):
    """Whether alerting works. A list names at most 100."""

    in_order: bool = Field(
        description="Nothing needs a look: nothing in `needs_a_look`"
    )
    needs_a_look: list[str] = Field(
        description="What keeps somebody from being told, is wrong with LuxSwirl "
        "itself, or keeps a summary report that is on from arriving, in words"
    )
    providers: list[ProviderHealth]
    problems: list[PlatformProblemShown] = Field(
        description="What is wrong with LuxSwirl itself now"
    )
    uncovered_count: int = Field(
        description="Enabled checks whose outage no enabled alert would tell, but for "
        "those in `left_out`"
    )
    uncovered: list[NamedCheck]
    left_out_count: int = Field(
        0,
        description="Enabled checks an alert that would tell leaves out by its own "
        "`exclude_tags`, and no other covers: left out on purpose, and no finding",
    )
    left_out: list[NamedCheck] = Field(default_factory=list)
    missing_alerts: list[StarterAlert] = Field(
        description="Kinds of alert there is none of; add_starter_alerts makes them"
    )
    can_be_accepted: list[AcceptableFinding] = Field(
        default_factory=list,
        description="What in `needs_a_look` may be a choice, for an editor to accept",
    )
    accepted: list[AcceptedFindingShown] = Field(
        default_factory=list,
        description="Findings left as they are on purpose, which `needs_a_look` leaves "
        "out. One comes back when it gets worse",
    )
    alerts_off: list[NamedAlert]
    alerts_without_provider: list[NamedAlert] = Field(
        description="Enabled alerts whose providers are all off or deleted, or that "
        "have none: they tell nobody"
    )
    snoozes: list[ActiveSnooze]
    windows: list[OpenWindow]
    last_days: dict[str, int] = Field(
        description="The notifications decided in the last 7 days, by what became of them"
    )
    noisiest: list[NoisyCheck] = Field(
        description="The checks most of those were sent about"
    )
    outside_watch: OutsideWatchState
    watching_agents: list[WatchingAgent] = Field(
        default_factory=list,
        description="The agents that tell their owner themselves when they cannot reach "
        "this server, or when it cannot send alerts",
    )
    agents: int
    agents_live: int
    database_size_bytes: int | None = Field(
        None, description="Read by an admin alone; null for anybody else"
    )


class StarterAlertsCreate(BaseModel):
    """Make the alerts an install should have and lacks."""

    model_config = ConfigDict(extra="forbid")

    notification_provider_ids: list[UUID] = Field(
        ..., min_length=1, max_length=MAX_PROVIDERS, description="Who they tell"
    )
    alerts: list[StarterAlert] | None = Field(
        None,
        min_length=1,
        max_length=len(StarterAlert),
        description="Which to make; every one there is none of, and that is not accepted as missing, when left out",
    )


class StarterOffer(BaseModel):
    """A missing alert as a form offers it."""

    value: StarterAlert
    name: str
    description: str
    accepted: bool = Field(description="There is none on purpose")


class StarterAlertsMade(BaseModel):
    """What was made. One there is an alert of already is passed over."""

    made: list[NamedAlert]
    had: list[StarterAlert]


class SnoozeProblem(BaseModel):
    """How long to tell nobody of a problem of LuxSwirl's own."""

    model_config = ConfigDict(extra="forbid")

    minutes: int = Field(60, ge=1, le=1440)
