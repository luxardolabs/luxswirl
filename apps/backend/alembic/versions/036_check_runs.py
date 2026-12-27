"""check_runs — a check run once because someone asked, saved or not.

A run waits here for its agent, its body encrypted until the agent takes it, and
holds the answer for an hour. The downgrade drops the runs with the table.

Revision ID: 7a41c0d95be2
Revises: 8e3b6f1d0c72
Create Date: 2026-12-26

"""

import sqlalchemy as sa
from alembic import op

revision = "7a41c0d95be2"
down_revision = "8e3b6f1d0c72"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "check_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "agent_id",
            sa.Uuid(),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            nullable=False,
            comment="The agent that runs it",
        ),
        sa.Column(
            "check_id",
            sa.Uuid(),
            sa.ForeignKey("checks.id", ondelete="CASCADE"),
            nullable=True,
            comment="The saved check it is a run of (NULL = one that is not saved)",
        ),
        sa.Column(
            "requested_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
            comment="The user who asked, and who may read it",
        ),
        sa.Column(
            "token_id",
            sa.Uuid(),
            sa.ForeignKey("api_tokens.id", ondelete="CASCADE"),
            nullable=True,
            comment="The token it was asked with (NULL = from the web)",
        ),
        sa.Column(
            "is_synthetic",
            sa.Boolean(),
            nullable=False,
            comment="Whether it runs a script, which is an admin's to ask for",
        ),
        sa.Column(
            "stored",
            sa.Boolean(),
            nullable=False,
            comment="Whether its result is the saved check's own too",
        ),
        sa.Column(
            "status",
            sa.String(20),
            nullable=False,
            comment="CheckRunStatus value (waiting, running, finished, failed)",
        ),
        sa.Column(
            "timeout_seconds",
            sa.Integer(),
            nullable=False,
            comment="The longest one attempt may take",
        ),
        sa.Column(
            "body",
            sa.Text(),
            nullable=True,
            comment="The check as the agent runs it, encrypted at rest (NULL once taken)",
        ),
        sa.Column(
            "result",
            sa.Text(),
            nullable=True,
            comment="What the agent answered, encrypted at rest",
        ),
        sa.Column(
            "keeps_answer",
            sa.Boolean(),
            nullable=False,
            comment="Whether the check, as handed over, keeps the start of a failed answer",
        ),
        sa.Column(
            "will_retry",
            sa.Boolean(),
            nullable=False,
            comment="Whether the result is a first attempt the agent tries again",
        ),
        sa.Column("error", sa.Text(), nullable=True, comment="Why it has no result"),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When a run still open is given up",
        ),
    )
    op.create_index("idx_check_runs_agent_status", "check_runs", ["agent_id", "status"])
    op.create_index("idx_check_runs_expires_at", "check_runs", ["expires_at"])
    op.create_index("ix_check_runs_check_id", "check_runs", ["check_id"])
    op.create_index("ix_check_runs_requested_by", "check_runs", ["requested_by"])
    op.create_index("ix_check_runs_token_id", "check_runs", ["token_id"])


def downgrade() -> None:
    op.drop_table("check_runs")
    # An earlier release has no function for it, and would fail it every time.
    op.execute("DELETE FROM job_configurations WHERE job_key = 'cleanup_check_runs'")
