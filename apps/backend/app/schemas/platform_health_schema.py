"""What is wrong with LuxSwirl itself, as the pass that watches it, the pages and the
API read it."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enum_model import PlatformProblemKind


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
