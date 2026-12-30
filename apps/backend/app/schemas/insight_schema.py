"""
Pydantic schemas for the answers that read across checks, agents and alerts: what
happened, how the fleet is now, and why an alert would or would not tell anyone.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enum_model import (
    CheckHealthStatus,
    CheckType,
    NotificationProviderType,
    NotificationStatus,
    OutageState,
)
from app.schemas.alert_trigger_type_schema import CheckTriggerType
from app.schemas.outage_acknowledgement_schema import OutageAcknowledged
from app.schemas.platform_health_schema import PlatformProblemShown

# How far back an answer about outages reads, a week, and the most it lists.
MAX_HOURS = 168
MAX_OUTAGES = 200
# The most notifications it lists of one outage, and of those about none.
MAX_NOTICES = 5
MAX_OTHER_NOTICES = 50


class SentNotice(BaseModel):
    """One notification: who it was for, what it said and what became of it."""

    sent_at: datetime = Field(description="When it was decided")
    alert_name: str
    provider_name: str
    status: NotificationStatus
    headline: str = Field(
        description="What it said, in one line; of one whose message was not kept, "
        "or never written, what it was about and the status it had"
    )
    why_not_sent: str | None = None


class Outage(BaseModel):
    """A check's failing results in a row, across the agents that run it."""

    check_id: UUID
    check_name: str
    check_type: CheckType
    started_at: datetime = Field(
        description="Its first failure, looked for as far back as results are kept; of a "
        "replicate check, in the last 14 days, and further back unless very many failed. "
        "Or its first notification when that was sent earlier still"
    )
    began_earlier: bool = Field(description="It was failing before the window too")
    start_known: bool = Field(
        True,
        description="False when it may have begun before `started_at`: the results that "
        "would say so are no longer kept, or could not be read in time",
    )
    ended_at: datetime | None = Field(
        None,
        description="The success that ended it; null on one over whose agent stopped "
        "reporting it",
    )
    state: OutageState
    duration_seconds: int = Field(description="Until it ended, or its last failure")
    failed_results: int
    error: str | None = Field(None, description="Its newest failure's")
    told: bool = Field(description="Somebody received a notification about it")
    held_by: list[str] = Field(
        default_factory=list,
        description="What held back a notification about it that no notice records: "
        "maintenance: <the window's name>",
    )
    acknowledgement: OutageAcknowledged | None = Field(
        None, description="Who said that they are on it, and when; null when nobody has"
    )
    notice_count: int = Field(description="How many alerts decided about it")
    notices: list[SentNotice] = Field(
        description="At most 5 of those, newest first: the newest, and the first"
    )


class HeldNotice(BaseModel):
    """A notification a maintenance window kept from being sent, or its reminders."""

    held_since: datetime = Field(
        description="When what it would have told was measured"
    )
    held_until: datetime | None = Field(
        None,
        description="When it was over, or was judged again after the window; null "
        "while it is held",
    )
    alert_name: str
    about: str = Field(description="The check, or the agent, it was about")
    check_id: UUID | None = None
    agent_id: UUID | None = None
    held_by: str = Field(description="maintenance: <the window's name>")


class WhatHappened(BaseModel):
    """The outages since a moment, those going on first and then the newest, and what
    else alerts sent."""

    since: datetime
    outage_count: int = Field(description="How many there were; `outages` may be fewer")
    checks_affected: int
    counted_all: bool = Field(
        description="False when there were too many to read, or to read in time: the "
        "counts and the notices are of the newest"
    )
    outages: list[Outage]
    other_notices: list[SentNotice] = Field(
        description="The newest 50 notifications about no outage here: a silent check or agent, a "
        "certificate, slow answers"
    )
    held: list[HeldNotice] = Field(
        default_factory=list,
        description="The newest 50 notifications maintenance windows held: nobody was "
        "sent them",
    )
    platform_problems: list[PlatformProblemShown] = Field(
        default_factory=list,
        description="What was wrong with LuxSwirl itself: an agent near its limits, a "
        "provider that failed",
    )


# How far back a check's last success is looked for: past the longest period and
# grace a heartbeat takes (31 and 7 days).
LAST_SUCCESS_DAYS = 40


class DownCheck(BaseModel):
    """A check that is down now."""

    check_id: UUID
    check_name: str
    last_success_at: datetime | None = Field(
        None,
        description=f"Null when it has not succeeded in the last {LAST_SUCCESS_DAYS} "
        "days, or when `last_success_known` is false",
    )
    last_success_known: bool = Field(
        True,
        description="False when its results could not be read in time, so nothing says "
        "when it last succeeded",
    )


class FlappingCheck(BaseModel):
    """A check that keeps failing and recovering."""

    check_id: UUID
    check_name: str
    outages: int


class SlowCheck(BaseModel):
    """A check that answers slower than it usually does."""

    check_id: UUID
    check_name: str
    recent_ms: float = Field(description="Its mean over the last hour")
    usual_ms: float = Field(description="Its mean over the week before")


class DegradedCheck(BaseModel):
    """A check that is up and slower than its own limit."""

    check_id: UUID
    check_name: str
    latency_ms: float = Field(description="The slowest of its agents' latest results")
    latency_warn_ms: int = Field(description="The limit it is over")


class LateHeartbeat(BaseModel):
    """A heartbeat that is up, whose call is due and still within its grace."""

    check_id: UUID
    check_name: str


class SilentCheck(BaseModel):
    """An enabled check with no current result."""

    check_id: UUID
    check_name: str
    agent_name: str | None = None


class AgentInTrouble(BaseModel):
    """An agent that needs a look, and why."""

    agent_id: UUID
    agent_name: str | None = None
    last_seen: datetime | None = None
    problems: list[str]


class FleetHealth(BaseModel):
    """How the fleet is now. Each list holds at most 100; its count is in `counts`."""

    server_version: str
    healthy: bool = Field(description="Nothing below needs a look")
    counts: dict[str, int]
    down: list[DownCheck]
    flapping: list[FlappingCheck]
    flapping_counted_all: bool = Field(
        True,
        description="False when the results of the time looked at could not all be read "
        "in time: more checks may be flapping",
    )
    slow: list[SlowCheck]
    degraded: list[DegradedCheck] = Field(
        default_factory=list, description="Up, and over their own latency_warn_ms"
    )
    late: list[LateHeartbeat] = Field(
        default_factory=list,
        description="Heartbeats that are up, whose call is due and still within its "
        "grace; `checks_degraded` counts them too",
    )
    silent: list[SilentCheck]
    agents: list[AgentInTrouble]
    platform_problems: list[PlatformProblemShown] = Field(
        default_factory=list,
        description="What is wrong with LuxSwirl itself now; alerting_health says whether "
        "anybody would be told of an outage",
    )


class NotifiedProvider(BaseModel):
    """A provider an alert sends through."""

    provider_id: UUID
    provider_name: str
    provider_type: NotificationProviderType | None = None
    held_by: str | None = Field(
        None, description="Why it would be sent nothing now; null when it would be"
    )


class ExplainedAlert(BaseModel):
    """One alert that covers a check, and what stands between the two now."""

    alert_id: UUID
    alert_name: str
    trigger_type: CheckTriggerType | None = Field(
        description="Null for one this release does not know, which never fires"
    )
    is_global: bool
    would_tell: bool = Field(
        description="A new outage that meets the alert's trigger would reach a provider"
    )
    held_by: list[str] = Field(
        description="What holds its notifications back now; a maintenance window on some "
        "of the agents that run the check holds only what those find"
    )
    providers: list[NotifiedProvider]
    last_notice: SentNotice | None = Field(
        None, description="The newest it decided about this check"
    )


class ExplainedAlerts(BaseModel):
    """The alerts that cover a check, and whether an outage of it would be told."""

    check_id: UUID
    check_name: str
    status: CheckHealthStatus
    would_tell: bool = Field(description="Whether any alert here would tell someone")
    alerts: list[ExplainedAlert]
    not_covering: list[str] = Field(
        description="Alerts that do not cover it though they are set for it, and why"
    )
