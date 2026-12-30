"""
Summary report models - the reports sent by email week by week or month by month, and
each one made.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import UUIDBaseModel, str_enum
from app.models.enum_model import (
    NotificationStatus,
    ReportFrequency,
    ReportScope,
    Weekday,
)


class SummaryReport(UUIDBaseModel):
    """
    Summary report model - which checks a report is about, when it goes out, and through
    which email provider.

    `next_due_at` is the one moment it waits for (`app/core/report_schedule.py`), moved on
    in the transaction that stores the report made for it: so each is made once, however
    late.
    """

    __tablename__ = "summary_reports"
    __table_args__ = (Index("idx_summary_reports_next_due_at", "next_due_at"),)

    name: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="What it is called, in its subject too"
    )

    is_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        comment="Whether it goes out by itself",
    )

    frequency: Mapped[ReportFrequency] = mapped_column(
        str_enum(ReportFrequency, 20),
        nullable=False,
        comment="How often it goes out (weekly, monthly)",
    )

    weekday: Mapped[Weekday | None] = mapped_column(
        str_enum(Weekday, 10),
        nullable=True,
        comment="The day a weekly one goes out (NULL for a monthly one)",
    )

    month_day: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="The day of the month a monthly one goes out, the last of a shorter month (NULL for a weekly one)",
    )

    send_time: Mapped[str] = mapped_column(
        String(5), nullable=False, comment="When on that day, HH:MM in its time zone"
    )

    time_zone: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="IANA time zone its times are read and written in",
    )

    scope: Mapped[ReportScope] = mapped_column(
        str_enum(ReportScope, 20),
        nullable=False,
        comment="Which checks it is about (all, tags, status_page)",
    )

    tags: Mapped[list[str]] = mapped_column(
        ARRAY(String(100)),
        nullable=False,
        default=list,
        server_default="{}",
        comment="With scope tags: each check that has one of these, or whose agent has",
    )

    status_page_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("status_pages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="With scope status_page: the page whose checks it is about (NULL = deleted since)",
    )

    notification_provider_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("notification_providers.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="The email provider it goes out through (NULL = deleted since)",
    )

    next_due_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When it is next due (NULL while it is off, or its time zone is not known)",
    )

    created_by: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="The username of who made it"
    )

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return f"<SummaryReport(id={self.id}, frequency={self.frequency!r})>"


class SummaryReportSend(UUIDBaseModel):
    """
    One report made, and its way to the mail server.

    `content` is what it says, as a viewer reads it, written once: every attempt sends
    the same, under the same Message-ID (the row's id), and it is what "the last one"
    shows.
    """

    __tablename__ = "summary_report_sends"
    __table_args__ = (
        Index(
            "uq_summary_report_sends_due",
            "report_id",
            "due_at",
            unique=True,
            postgresql_where="due_at IS NOT NULL",
        ),
        Index("idx_summary_report_sends_made", "report_id", "made_at"),
        Index(
            "idx_summary_report_sends_waiting",
            "next_attempt_at",
            postgresql_where="status IN ('pending', 'sending', 'retrying')",
        ),
    )

    report_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("summary_reports.id", ondelete="CASCADE"),
        nullable=False,
        comment="The report it is one of",
    )

    due_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="The moment it was due (NULL = somebody asked for it)",
    )

    asked_by: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="The username of who asked for it (NULL = it was due)",
    )

    made_at: Mapped[datetime] = mapped_column(
        nullable=False, comment="When its figures were read"
    )

    content: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, comment="What it says (ReportContent)"
    )

    status: Mapped[NotificationStatus] = mapped_column(
        str_enum(NotificationStatus, 50),
        nullable=False,
        comment="Where its delivery stands (pending, sending, retrying, sent, failed, suppressed)",
    )

    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        comment="Delivery attempts made",
    )

    next_attempt_at: Mapped[datetime | None] = mapped_column(
        nullable=True, comment="When it is next tried (NULL once its delivery ended)"
    )

    lease_expires_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When the attempt under way counts as lost, its server having ended",
    )

    ended_at: Mapped[datetime | None] = mapped_column(
        nullable=True, comment="When its delivery ended, sent or given up"
    )

    error_message: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="Why the last attempt failed (NULL = it did not)"
    )

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return f"<SummaryReportSend(id={self.id}, status={self.status!r})>"
