"""heartbeat_calls and heartbeat_runs — what a heartbeat's job says, and its runs.

The history starts here. `heartbeats` gains the settings a call and a run are held to,
all of them off, and the time the last run took. An earlier release ignores all of it.
The downgrade drops the tables and the columns.

Revision ID: 9e4b1c7a52d8
Revises: 3b8f20c6d9e1
Create Date: 2026-12-30

"""

from uuid import UUID

import sqlalchemy as sa
from alembic import op

revision = "9e4b1c7a52d8"
down_revision = "3b8f20c6d9e1"
branch_labels = None
depends_on = None


def _check_id() -> sa.Column[UUID]:
    return sa.Column(
        "check_id",
        sa.Uuid(),
        sa.ForeignKey("checks.id", ondelete="CASCADE"),
        nullable=False,
        comment="The heartbeat's check",
    )


def upgrade() -> None:
    op.add_column(
        "heartbeats",
        sa.Column(
            "max_run_seconds",
            sa.Integer(),
            nullable=True,
            comment="How long one run may take before the check is down (NULL = no limit)",
        ),
    )
    op.add_column(
        "heartbeats",
        sa.Column(
            "tell_unusual_runs",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether a run much longer or shorter than the others is a failure",
        ),
    )
    op.add_column(
        "heartbeats",
        sa.Column(
            "must_contain",
            sa.ARRAY(sa.Text()),
            nullable=True,
            comment="What the text of a good call must have, each of them",
        ),
    )
    op.add_column(
        "heartbeats",
        sa.Column(
            "must_not_contain",
            sa.ARRAY(sa.Text()),
            nullable=True,
            comment="What the text of a good call must not have, any of them",
        ),
    )
    op.add_column(
        "heartbeats",
        sa.Column(
            "last_run_seconds",
            sa.Float(),
            nullable=True,
            comment="How long the last run took that said when it started",
        ),
    )
    op.create_table(
        "heartbeat_calls",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _check_id(),
        sa.Column(
            "called_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When the call was taken",
        ),
        sa.Column(
            "kind",
            sa.String(10),
            nullable=False,
            comment="start, success, fail, exit (it gave its exit status) or log (a note)",
        ),
        sa.Column(
            "exit_status",
            sa.SmallInteger(),
            nullable=True,
            comment="The exit status it gave, 0 to 255",
        ),
        sa.Column(
            "run_id",
            sa.Uuid(),
            nullable=True,
            comment="The run's id, when the job gave one (?rid=)",
        ),
        sa.Column(
            "failure",
            sa.Text(),
            nullable=True,
            comment="Why the call was counted a failure; NULL for a good one, a start and a note",
        ),
        sa.Column(
            "source_address",
            sa.String(45),
            nullable=True,
            comment="The IP address the call came from",
        ),
        sa.Column(
            "user_agent",
            sa.String(500),
            nullable=True,
            comment="What the client called itself",
        ),
        sa.Column(
            "text",
            sa.Text(),
            nullable=True,
            comment="The end of what the job sent, masked",
        ),
        sa.Column(
            "sent_text",
            sa.Boolean(),
            nullable=False,
            comment="Whether it sent any: with no text here, that is no longer kept",
        ),
    )
    op.create_index(
        "idx_heartbeat_calls_check", "heartbeat_calls", ["check_id", "called_at"]
    )
    op.create_table(
        "heartbeat_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _check_id(),
        sa.Column(
            "run_id",
            sa.Uuid(),
            nullable=True,
            comment="The id the job gave it (?rid=)",
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When its start was called",
        ),
        sa.Column(
            "ended_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When its end was called (NULL = not yet, or never)",
        ),
        sa.Column(
            "ends_by",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it is past the limit for one run (NULL = none)",
        ),
        sa.Column(
            "overran_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it brought the check down for being past its limit",
        ),
        sa.Column(
            "state",
            sa.String(10),
            nullable=False,
            comment="running, succeeded, failed or lost (another began and its end never came)",
        ),
        sa.Column(
            "exit_status",
            sa.SmallInteger(),
            nullable=True,
            comment="The exit status it ended with, if given",
        ),
        sa.Column(
            "unusual",
            sa.String(10),
            nullable=True,
            comment="longer or shorter, when it took much more or less time than the others",
        ),
    )
    op.create_index(
        "idx_heartbeat_runs_check", "heartbeat_runs", ["check_id", "started_at"]
    )
    op.create_index(
        "idx_heartbeat_runs_ends_by",
        "heartbeat_runs",
        ["ends_by"],
        postgresql_where=sa.text("state = 'running' AND overran_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("heartbeat_runs")
    op.drop_table("heartbeat_calls")
    for column in (
        "last_run_seconds",
        "must_not_contain",
        "must_contain",
        "tell_unusual_runs",
        "max_run_seconds",
    ):
        op.drop_column("heartbeats", column)
