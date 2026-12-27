"""maintenance_windows — planned work, while which notifications are held.

`maintenance_windows` says when each is open and what it covers, with the checks and
agents it names in two tables beside it. `maintenance_holds` keeps what a window held,
which no notification row says: a row would make the outage look told.
`notification_logs.held_by` names the window that held a notification decided before it
opened, whose delivery then waits.

An earlier release knows none of it: after a downgrade a held row is delivered.

Revision ID: 7a4e1c93b5d8
Revises: 7a41c0d95be2
Create Date: 2026-12-26

"""

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "7a4e1c93b5d8"
down_revision = "7a41c0d95be2"
branch_labels = None
depends_on = None


def _made_and_changed() -> tuple[sa.Column[datetime], sa.Column[datetime]]:
    return (
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
            comment="Timestamp when record was created",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
            comment="Timestamp when record was last updated",
        ),
    )


def _names(table: str, column: str, of: str, comment: str) -> None:
    op.create_table(
        table,
        sa.Column(
            "window_id",
            sa.Uuid(),
            sa.ForeignKey("maintenance_windows.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The window",
        ),
        sa.Column(
            column,
            sa.Uuid(),
            sa.ForeignKey(of, ondelete="CASCADE"),
            primary_key=True,
            comment=comment,
        ),
    )
    op.create_index(f"ix_{table}_{column}", table, [column])


def upgrade() -> None:
    op.create_table(
        "maintenance_windows",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key"),
        sa.Column(
            "name",
            sa.String(255),
            nullable=False,
            comment="What it is called where a notification it held is shown",
        ),
        sa.Column(
            "kind",
            sa.String(20),
            nullable=False,
            comment="How often it opens (once, weekly)",
        ),
        sa.Column(
            "starts_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When a one-off window opens (NULL for a weekly one)",
        ),
        sa.Column(
            "ends_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When a one-off window closes (NULL for a weekly one)",
        ),
        sa.Column(
            "days",
            sa.ARRAY(sa.String(10)),
            nullable=False,
            server_default="{}",
            comment="The days a weekly window opens on, by name",
        ),
        sa.Column(
            "start_time",
            sa.String(5),
            nullable=True,
            comment="When on those days it opens, HH:MM in its time zone",
        ),
        sa.Column(
            "duration_minutes",
            sa.Integer(),
            nullable=True,
            comment="How long a weekly window stays open, in elapsed time",
        ),
        sa.Column(
            "time_zone",
            sa.String(64),
            nullable=False,
            comment="IANA time zone its times are read and shown in",
        ),
        sa.Column(
            "ended_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When somebody last ended it early: the opening this falls in closed then",
        ),
        sa.Column(
            "tags",
            sa.ARRAY(sa.String(100)),
            nullable=False,
            server_default="{}",
            comment="It covers every check and agent with one of these",
        ),
        sa.Column(
            "include_dependents",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether it covers the checks that depend on a covered one, at any distance",
        ),
        sa.Column(
            "show_on_status_pages",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether a status page that shows a check it covers says so",
        ),
        sa.Column(
            "public_text",
            sa.String(500),
            nullable=True,
            comment="What a status page says of it: all it shows besides its times",
        ),
        sa.Column(
            "created_by",
            sa.String(255),
            nullable=True,
            comment="Username of who made it",
        ),
        *_made_and_changed(),
    )
    op.create_index(
        "idx_maintenance_windows_ends_at", "maintenance_windows", ["ends_at"]
    )
    _names("maintenance_window_checks", "check_id", "checks.id", "A check it names")
    _names("maintenance_window_agents", "agent_id", "agents.id", "An agent it names")
    op.create_table(
        "maintenance_holds",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key"),
        sa.Column(
            "alert_id",
            sa.Uuid(),
            sa.ForeignKey("alerts.id", ondelete="CASCADE"),
            nullable=False,
            comment="The alert that would have told",
        ),
        sa.Column(
            "check_id",
            sa.Uuid(),
            sa.ForeignKey("checks.id", ondelete="CASCADE"),
            nullable=True,
            comment="The check it is about (NULL for an agent gone silent)",
        ),
        sa.Column(
            "agent_id",
            sa.Uuid(),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            nullable=True,
            comment="The agent it is about, or that alone was covered of those that run the check",
        ),
        sa.Column(
            "window_id",
            sa.Uuid(),
            sa.ForeignKey("maintenance_windows.id", ondelete="SET NULL"),
            nullable=True,
            comment="The window that held it (NULL once deleted)",
        ),
        sa.Column(
            "window_name",
            sa.String(255),
            nullable=False,
            comment="The window's name as it held it",
        ),
        sa.Column(
            "since",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When what it held was measured",
        ),
        sa.Column(
            "uncovered_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it was first seen that no window holds it any longer (NULL while one does)",
        ),
        sa.Column(
            "released_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it ended: the alert was judged again, or there was nothing left to tell",
        ),
        *_made_and_changed(),
    )
    op.create_index(
        "idx_maintenance_holds_open",
        "maintenance_holds",
        ["alert_id", "check_id"],
        postgresql_where=sa.text("released_at IS NULL"),
    )
    for name, column in (
        ("check", "check_id"),
        ("agent", "agent_id"),
        ("window", "window_id"),
        ("released_at", "released_at"),
    ):
        op.create_index(f"idx_maintenance_holds_{name}", "maintenance_holds", [column])
    op.add_column(
        "notification_logs",
        sa.Column(
            "held_by",
            sa.String(255),
            nullable=True,
            comment="The maintenance window that held its delivery (NULL = none did)",
        ),
    )


def downgrade() -> None:
    op.drop_column("notification_logs", "held_by")
    op.drop_table("maintenance_holds")
    op.drop_table("maintenance_window_agents")
    op.drop_table("maintenance_window_checks")
    op.drop_table("maintenance_windows")
