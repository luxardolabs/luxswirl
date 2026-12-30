"""
Heartbeat call model - one call a heartbeat's job made.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, ForeignKey, Index, SmallInteger, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base, LenientStrEnum
from app.models.enum_model import HeartbeatCallKind


class HeartbeatCallRow(Base):
    """
    A call of a heartbeat's address, whatever it said.

    A heartbeat keeps its newest calls, and the text of the newest of those, each to a
    bound of its own (`CALLS_KEPT`, `TEXT_KEPT_BYTES`). The text is masked before it is
    stored, unencrypted as a failed result's is, and an editor's to read, as the
    address and the client are.
    """

    __tablename__ = "heartbeat_calls"
    __table_args__ = (Index("idx_heartbeat_calls_check", "check_id", "called_at"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        nullable=False,
        comment="The heartbeat's check",
    )

    called_at: Mapped[datetime] = mapped_column(
        nullable=False, comment="When the call was taken"
    )

    # None for a kind this release does not know (a later one's, after a rollback).
    kind: Mapped[HeartbeatCallKind | None] = mapped_column(
        LenientStrEnum(HeartbeatCallKind, 10),
        nullable=False,
        comment="start, success, fail, exit (it gave its exit status) or log (a note)",
    )

    exit_status: Mapped[int | None] = mapped_column(
        SmallInteger, nullable=True, comment="The exit status it gave, 0 to 255"
    )

    run_id: Mapped[UUID | None] = mapped_column(
        Uuid, nullable=True, comment="The run's id, when the job gave one (?rid=)"
    )

    failure: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Why the call was counted a failure; NULL for a good one, a start and a note",
    )

    source_address: Mapped[str | None] = mapped_column(
        String(45), nullable=True, comment="The IP address the call came from"
    )

    user_agent: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="What the client called itself"
    )

    text: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="The end of what the job sent, masked"
    )

    sent_text: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        comment="Whether it sent any: with no text here, that is no longer kept",
    )
