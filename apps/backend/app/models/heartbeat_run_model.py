"""
Heartbeat run model - one run of a heartbeat's job, from its start to its end.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import ForeignKey, Index, SmallInteger, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base, LenientStrEnum
from app.models.enum_model import HeartbeatRunState, UnusualRun


class HeartbeatRun(Base):
    """
    A run of a heartbeat's job that said when it started.

    Its row is written by the start and ended by the call that ends it: the one with the
    same run id, or, for a start with none, the next end that has none. A heartbeat
    keeps its newest `RUNS_KEPT`.
    """

    __tablename__ = "heartbeat_runs"
    __table_args__ = (
        Index("idx_heartbeat_runs_check", "check_id", "started_at"),
        Index(
            "idx_heartbeat_runs_ends_by",
            "ends_by",
            postgresql_where=text("state = 'running' AND overran_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        nullable=False,
        comment="The heartbeat's check",
    )

    run_id: Mapped[UUID | None] = mapped_column(
        Uuid, nullable=True, comment="The id the job gave it (?rid=)"
    )

    started_at: Mapped[datetime] = mapped_column(
        nullable=False, comment="When its start was called"
    )

    ended_at: Mapped[datetime | None] = mapped_column(
        nullable=True, comment="When its end was called (NULL = not yet, or never)"
    )

    ends_by: Mapped[datetime | None] = mapped_column(
        nullable=True, comment="When it is past the limit for one run (NULL = none)"
    )

    overran_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When it brought the check down for being past its limit",
    )

    # None for a state this release does not know (a later one's, after a rollback).
    state: Mapped[HeartbeatRunState | None] = mapped_column(
        LenientStrEnum(HeartbeatRunState, 10),
        nullable=False,
        comment="running, succeeded, failed or lost (another began and its end never came)",
    )

    exit_status: Mapped[int | None] = mapped_column(
        SmallInteger, nullable=True, comment="The exit status it ended with, if given"
    )

    unusual: Mapped[UnusualRun | None] = mapped_column(
        LenientStrEnum(UnusualRun, 10),
        nullable=True,
        comment="longer or shorter, when it took much more or less time than the others",
    )

    @property
    def run_seconds(self) -> float | None:
        """How long it took; None while it runs, and when its end was never heard."""
        if self.ended_at is None:
            return None
        return (self.ended_at - self.started_at).total_seconds()
