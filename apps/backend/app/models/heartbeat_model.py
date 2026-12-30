"""
Heartbeat model - what a heartbeat check has beside its check.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.encrypted_types import EncryptedString
from app.models.base_model import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.check_model import Check

# What the check's required target holds: a heartbeat connects to nothing.
HEARTBEAT_TARGET = "heartbeat"


class Heartbeat(TimestampMixin, Base):
    """
    Heartbeat model - the address a job calls, and when its call is next due.

    One row for each check of type `heartbeat`, whose `interval_seconds` is how
    often the job runs, or, for one with a `schedule`, the longest its next runs are
    apart, which is what an earlier release waits for. A call and a missed deadline are both stored as ordinary
    results of the check; this row says when the next one is late, and what the
    last one said, which stands until then however old the result is.
    """

    __tablename__ = "heartbeats"
    __table_args__ = (Index("idx_heartbeats_due_at", "due_at"),)

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The check this heartbeat is",
    )

    token_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
        comment="SHA-256 of the token in the address the job calls",
    )

    token: Mapped[str] = mapped_column(
        EncryptedString(1000),
        nullable=False,
        comment="The token itself, encrypted at rest, to show its address again",
    )

    grace_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="How late a call may be before it is missed",
    )

    schedule: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        comment="When the job runs: type, lines, time_zone (NULL = every interval)",
    )

    due_at: Mapped[datetime] = mapped_column(
        nullable=False,
        comment="When the next call is missed, its grace included",
    )

    waiting_since: Mapped[datetime] = mapped_column(
        nullable=False,
        comment="What the wait counts from: the last call, or when it was made or enabled",
    )

    last_call_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When the job last called (NULL = never)",
    )

    last_success: Mapped[bool | None] = mapped_column(
        nullable=True,
        comment="What its last result said (NULL = none since it was made or enabled)",
    )

    last_result_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When its last result was stored",
    )

    max_run_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="How long one run may take before the check is down (NULL = no limit)",
    )

    tell_unusual_runs: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
        comment="Whether a run much longer or shorter than the others is a failure",
    )

    must_contain: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text),
        nullable=True,
        comment="What the text of a good call must have, each of them",
    )

    must_not_contain: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text),
        nullable=True,
        comment="What the text of a good call must not have, any of them",
    )

    last_run_seconds: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        comment="How long the last run took that said when it started",
    )

    # Whoever holds a heartbeat has read its check: this finds it in the session.
    check: Mapped[Check] = relationship()

    def is_late(self, now: datetime, running_since: datetime | None) -> bool:
        """Whether, up so far, its call is due and still within its grace, with no run
        going on that began since its last one: the rule that `is_late` in
        heartbeat_activity_crud reads in SQL."""
        due = self.due_at - timedelta(seconds=self.grace_seconds)
        running = running_since is not None and running_since >= self.waiting_since
        return self.last_success is True and due < now and not running
