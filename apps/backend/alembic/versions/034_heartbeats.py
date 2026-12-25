"""heartbeats — checks a job calls, owned by an agent row of the server's own.

A check and its results name an agent. The ones no agent runs are owned by one
built-in row, marked by `agents.is_server` and made when first needed. It is
stored as disabled, so no key, job or selector ever reaches it, and an earlier
release reads it as a disabled agent.

`heartbeats` holds what a check of type `heartbeat` has beside its check: the
address its job calls, when the next call is due and what its last result said. The downgrade deletes those
checks with their results, since an earlier release cannot read their type.

Revision ID: 5d2c9b7e4f13
Revises: c81e4f7a2d90
Create Date: 2026-12-25

"""

import sqlalchemy as sa
from alembic import op

revision = "5d2c9b7e4f13"
down_revision = "c81e4f7a2d90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "is_server",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether this is the built-in row that owns what the server watches",
        ),
    )
    op.create_index(
        "uq_agents_is_server",
        "agents",
        ["is_server"],
        unique=True,
        postgresql_where=sa.text("is_server"),
    )
    op.create_table(
        "heartbeats",
        sa.Column(
            "check_id",
            sa.Uuid(),
            sa.ForeignKey("checks.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The check this heartbeat is",
        ),
        sa.Column(
            "token_hash",
            sa.String(64),
            nullable=False,
            unique=True,
            comment="SHA-256 of the token in the address the job calls",
        ),
        sa.Column(
            "token",
            sa.String(1000),
            nullable=False,
            comment="The token itself, encrypted at rest, to show its address again",
        ),
        sa.Column(
            "grace_seconds",
            sa.Integer(),
            nullable=False,
            comment="How late a call may be before it is missed",
        ),
        sa.Column(
            "due_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When the next call is missed, its grace included",
        ),
        sa.Column(
            "waiting_since",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="What the wait counts from: the last call, or when it was made or enabled",
        ),
        sa.Column(
            "last_call_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the job last called (NULL = never)",
        ),
        sa.Column(
            "last_success",
            sa.Boolean(),
            nullable=True,
            comment="What its last result said (NULL = none since it was made or enabled)",
        ),
        sa.Column(
            "last_result_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When its last result was stored",
        ),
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
    op.create_index("idx_heartbeats_due_at", "heartbeats", ["due_at"])


def downgrade() -> None:
    op.execute("DELETE FROM checks WHERE check_type = 'heartbeat'")
    op.drop_table("heartbeats")
    # An earlier release has no function for it, and would fail it every minute.
    op.execute("DELETE FROM job_configurations WHERE job_key = 'check_heartbeats'")
    op.execute("DELETE FROM agents WHERE is_server")
    op.drop_index("uq_agents_is_server", table_name="agents")
    op.drop_column("agents", "is_server")
