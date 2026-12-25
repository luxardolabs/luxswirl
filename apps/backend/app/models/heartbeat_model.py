"""
Heartbeat model - what a heartbeat check has beside its check.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.encrypted_types import EncryptedString
from app.models.base_model import Base, TimestampMixin

# What the check's required target holds: a heartbeat connects to nothing.
HEARTBEAT_TARGET = "heartbeat"


class Heartbeat(TimestampMixin, Base):
    """
    Heartbeat model - the address a job calls, and when its call is next due.

    One row for each check of type `heartbeat`, whose `interval_seconds` is how
    often the job runs. A call and a missed deadline are both stored as ordinary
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
