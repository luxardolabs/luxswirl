"""summary_reports — the reports that go out by email each week or month.

`summary_reports` holds each report and `summary_report_sends` every one made, with what
it said and its way to the mail server. Both start empty.

An earlier release knows neither, nor the scheduler job that sends them, which would fail
there at every run: the downgrade deletes the job with the tables.

Revision ID: d4e91b7c2a58
Revises: 3b8f20c6d9e1
Create Date: 2026-12-30

"""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d4e91b7c2a58"
down_revision = "3b8f20c6d9e1"
branch_labels = None
depends_on = None


def _stamps() -> list[sa.Column[datetime]]:
    return [
        sa.Column(
            name,
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
            comment=comment,
        )
        for name, comment in (
            ("created_at", "Timestamp when record was created"),
            ("updated_at", "Timestamp when record was last updated"),
        )
    ]


def _id() -> sa.Column[UUID]:
    return sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key")


def upgrade() -> None:
    op.create_table(
        "summary_reports",
        _id(),
        sa.Column(
            "name",
            sa.String(255),
            nullable=False,
            comment="What it is called, in its subject too",
        ),
        sa.Column(
            "is_enabled",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether it goes out by itself",
        ),
        sa.Column(
            "frequency",
            sa.String(20),
            nullable=False,
            comment="How often it goes out (weekly, monthly)",
        ),
        sa.Column(
            "weekday",
            sa.String(10),
            nullable=True,
            comment="The day a weekly one goes out (NULL for a monthly one)",
        ),
        sa.Column(
            "month_day",
            sa.Integer(),
            nullable=True,
            comment="The day of the month a monthly one goes out, the last of a shorter month (NULL for a weekly one)",
        ),
        sa.Column(
            "send_time",
            sa.String(5),
            nullable=False,
            comment="When on that day, HH:MM in its time zone",
        ),
        sa.Column(
            "time_zone",
            sa.String(64),
            nullable=False,
            comment="IANA time zone its times are read and written in",
        ),
        sa.Column(
            "scope",
            sa.String(20),
            nullable=False,
            comment="Which checks it is about (all, tags, status_page)",
        ),
        sa.Column(
            "tags",
            postgresql.ARRAY(sa.String(100)),
            nullable=False,
            server_default="{}",
            comment="With scope tags: each check that has one of these, or whose agent has",
        ),
        sa.Column(
            "status_page_id",
            sa.Uuid(),
            sa.ForeignKey("status_pages.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
            comment="With scope status_page: the page whose checks it is about (NULL = deleted since)",
        ),
        sa.Column(
            "notification_provider_id",
            sa.Uuid(),
            sa.ForeignKey("notification_providers.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
            comment="The email provider it goes out through (NULL = deleted since)",
        ),
        sa.Column(
            "next_due_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it is next due (NULL while it is off, or its time zone is not known)",
        ),
        sa.Column(
            "created_by",
            sa.String(255),
            nullable=True,
            comment="The username of who made it",
        ),
        *_stamps(),
    )
    op.create_index(
        "idx_summary_reports_next_due_at", "summary_reports", ["next_due_at"]
    )
    op.create_table(
        "summary_report_sends",
        _id(),
        sa.Column(
            "report_id",
            sa.Uuid(),
            sa.ForeignKey("summary_reports.id", ondelete="CASCADE"),
            nullable=False,
            comment="The report it is one of",
        ),
        sa.Column(
            "due_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="The moment it was due (NULL = somebody asked for it)",
        ),
        sa.Column(
            "asked_by",
            sa.String(255),
            nullable=True,
            comment="The username of who asked for it (NULL = it was due)",
        ),
        sa.Column(
            "made_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When its figures were read",
        ),
        sa.Column(
            "content",
            postgresql.JSONB(),
            nullable=False,
            comment="What it says (ReportContent)",
        ),
        sa.Column(
            "status",
            sa.String(50),
            nullable=False,
            comment="Where its delivery stands (pending, sending, retrying, sent, failed, suppressed)",
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            server_default="0",
            comment="Delivery attempts made",
        ),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it is next tried (NULL once its delivery ended)",
        ),
        sa.Column(
            "lease_expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the attempt under way counts as lost, its server having ended",
        ),
        sa.Column(
            "ended_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When its delivery ended, sent or given up",
        ),
        sa.Column(
            "error_message",
            sa.Text(),
            nullable=True,
            comment="Why the last attempt failed (NULL = it did not)",
        ),
        *_stamps(),
    )
    op.create_index(
        "uq_summary_report_sends_due",
        "summary_report_sends",
        ["report_id", "due_at"],
        unique=True,
        postgresql_where=sa.text("due_at IS NOT NULL"),
    )
    op.create_index(
        "idx_summary_report_sends_made",
        "summary_report_sends",
        ["report_id", "made_at"],
    )
    op.create_index(
        "idx_summary_report_sends_waiting",
        "summary_report_sends",
        ["next_attempt_at"],
        postgresql_where=sa.text("status IN ('pending', 'sending', 'retrying')"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM job_configurations WHERE job_key = 'send_summary_reports'")
    op.drop_table("summary_report_sends")
    op.drop_table("summary_reports")
