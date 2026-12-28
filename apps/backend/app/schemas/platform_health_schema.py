"""What is wrong with LuxSwirl itself, as the pass that watches it, the pages and the
API read it."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Self
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enum_model import PlatformProblemKind
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.base import NotificationContext
from app.schemas.alert_schema import SendDecision

# The problems of an agent, which a maintenance window can cover.
AGENT_KINDS = frozenset(
    {
        PlatformProblemKind.AGENT_NEAR_LIMIT,
        PlatformProblemKind.AGENT_LOSING_RESULTS,
        PlatformProblemKind.AGENT_BACKLOG,
    }
)


@dataclass(frozen=True, slots=True)
class Finding:
    """One thing wrong now, as `PlatformHealthCoreService` read it."""

    kind: PlatformProblemKind
    subject_key: str
    subject_name: str
    detail: str
    subject_id: UUID | None = None
    # When it began, when that is known: the first of the sends that failed.
    since: datetime | None = None
    # When it last got worse, of one shown for a while after: what was told of before
    # is no news again when its agent is back from a pause.
    latest: datetime | None = None
    # What must stay the same for it to be a problem at all; another value at the next
    # pass is progress.
    marker: str | None = None
    # How long it must last before anybody is told.
    lasting: timedelta = timedelta()
    # Better than what makes it a problem and not yet good: one going on goes on, and
    # none begins.
    in_between: bool = False

    @property
    def key(self) -> tuple[PlatformProblemKind, str]:
        return (self.kind, self.subject_key)

    def moved_on_from(self, marker: str | None) -> bool:
        """Whether there was progress since the problem's `marker`: another row is the
        oldest of its queue. An agent's backlog ("<batches> <when the oldest was
        made>") must have got less too."""
        if self.marker == marker:
            return False
        if self.kind != PlatformProblemKind.AGENT_BACKLOG or not (
            marker and self.marker
        ):
            return True
        was, _, was_oldest = marker.partition(" ")
        held, _, oldest = self.marker.partition(" ")
        return oldest != was_oldest and int(held) < int(was)


@dataclass(frozen=True, slots=True)
class ProviderSends:
    """How a provider's sends went last."""

    last_received_at: datetime | None
    failed: int = 0
    failing_since: datetime | None = None
    error: str | None = None
    # Why a test failed that was made since somebody last received a notification.
    test_error: str | None = None
    # What is known to be wrong with it where no failed send is on record.
    known: str | None = None

    @property
    def failing(self) -> bool:
        return self.failed > 0 or self.known is not None

    @property
    def trouble(self) -> str | None:
        """Why the next send is not to be relied on; None when it is."""
        if self.failing:
            return self.told()
        return f"Its last test failed: {self.test_error}" if self.test_error else None

    def told(self) -> str:
        """That they fail, as every page and answer says it."""
        if self.known is not None:
            return self.known
        sends = "send" if self.failed == 1 else f"{self.failed} sends"
        return f"Its last {sends} failed" + (f": {self.error}" if self.error else "")


@dataclass(frozen=True, slots=True)
class PlatformNotice:
    """One notification to queue, or (`unsent`) an end to record unsent."""

    alert_id: UUID
    problem_id: UUID
    agent_id: UUID | None
    state_key: str
    decision: SendDecision
    provider_ids: tuple[UUID, ...]
    context: NotificationContext
    # Why the end is told to nobody, recorded in place of a notification.
    unsent: str | None = None
    # The row of an untold start this tells late.
    untold: NotificationLog | None = None


class PlatformWatchCounts(BaseModel):
    """What one pass over LuxSwirl's own problems found and did."""

    going_on: int = 0
    opened: int = 0
    ended: int = 0
    notified: int = 0
    recovered: int = 0
    held: int = 0
    failed: int = 0

    def as_dict(self) -> dict[str, int]:
        """The scheduler job's output: `errors` has a pass that could not decide an
        alert recorded as one that ended with errors, which stops the alive call."""
        return {**self.model_dump(), "errors": self.failed}


class PlatformProblemShown(BaseModel):
    """Something wrong with LuxSwirl itself, as a person reads it."""

    id: UUID | None = Field(
        None, description="Null for one just begun, which cannot be snoozed yet"
    )
    kind: PlatformProblemKind | None = Field(
        description="Null for one this release does not know"
    )
    subject: str = Field(description="The agent, provider, job or queue it is about")
    subject_id: UUID | None = Field(None, description="The agent's or provider's id")
    detail: str
    began_at: datetime
    ended_at: datetime | None = Field(None, description="Null while it goes on")
    snoozed_until: datetime | None = None
    held_by: str | None = Field(
        None, description="maintenance: <the window that held a notification of it>"
    )

    def named_for(self, *, notifications: bool = True, agents: bool = True) -> Self:
        """The problem as a token reads it: one that may not read of providers, or of
        agents, learns that one is in trouble, and not which or why."""
        if self.kind == PlatformProblemKind.PROVIDER_FAILING and not notifications:
            subject, detail = "A notification provider", "Its last sends failed"
        elif self.kind in AGENT_KINDS and not agents:
            subject, detail = "An agent", "Is in trouble"
        else:
            return self
        return self.model_copy(
            update={"subject": subject, "subject_id": None, "detail": detail}
        )
