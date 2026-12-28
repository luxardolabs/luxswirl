"""
Platform problem model - something wrong with LuxSwirl itself, from when it began to
when it was over.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, DateTime, Index, String, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base, LenientStrEnum, UUIDPrimaryKeyMixin
from app.models.enum_model import PlatformProblemKind


class PlatformProblem(Base, UUIDPrimaryKeyMixin):
    """
    One episode of one problem: an agent near its limits, a provider whose sends
    fail, a job that keeps failing.

    The watch pass (`PlatformWatchCoreService`) writes it from what
    `PlatformHealthCoreService` reads. It is open once it lasted as long as its kind
    must (`opened_at`), and a Platform health alert then tells of it: the row is that
    notification's subject (`notification_logs.platform_problem_id`), as a check or an
    agent is of others.
    """

    __tablename__ = "platform_problems"
    __table_args__ = (
        # One row at a time for each problem that is not over.
        Index(
            "uq_platform_problems_going_on",
            "kind",
            "subject_key",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index("idx_platform_problems_ended_at", "ended_at"),
    )

    # None for a kind this release does not know (a later one's, after a rollback).
    kind: Mapped[PlatformProblemKind | None] = mapped_column(
        LenientStrEnum(PlatformProblemKind, 50),
        nullable=False,
        comment="What is wrong (agent_near_limit, agent_losing_results, agent_backlog, provider_failing, job_failing, alerting_stuck)",
    )

    subject_key: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="What it is about: an agent's or a provider's id, a job's key, or a queue's name",
    )

    subject_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        nullable=True,
        comment="The agent or the notification provider it is about (NULL for a job or a queue)",
    )

    subject_name: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="What a notification calls it"
    )

    detail: Mapped[str] = mapped_column(
        Text, nullable=False, comment="What is wrong, in words, as last seen"
    )

    marker: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="What must stay as it is for the problem to last (the oldest row of a queue); another value is progress",
    )

    began_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, comment="When it was first so"
    )

    opened_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When it had lasted long enough to be told of (NULL = not yet)",
    )

    clear_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Since when it is not so any more, while that may not last",
    )

    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When it was over (NULL while it goes on)",
    )

    is_withdrawn: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        comment="Over since what it is about was switched off or deleted, not since it was well: no end is told",
    )

    snoozed_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Until when nobody is told of it",
    )

    held_by: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="The maintenance window that holds what there is to tell of it",
    )

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return (
            f"<PlatformProblem(id={self.id}, kind={self.kind!r}, "
            f"subject={self.subject_key!r})>"
        )
