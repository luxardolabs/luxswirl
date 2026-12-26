"""late_results — a cut-off agent's results are decided together.

An agent that was cut off sends what it stored once it is back. Until it says that it
has sent it all (`agent_backlogs`), its queued results wait for each other
(`alert_decision_queue.agent_id`), and its newest late result of a check says where the
late ones begin (`late_from`), so an outage that was over when it arrived is not told.

Both columns are NULL for every result queued before, and for one an earlier release
queues: those are decided at once, as before.

Revision ID: 8e3b6f1d0c72
Revises: 5d2c9b7e4f13
Create Date: 2026-12-26

"""

import sqlalchemy as sa
from alembic import op

revision = "8e3b6f1d0c72"
down_revision = "5d2c9b7e4f13"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "alert_decision_queue",
        sa.Column(
            "late_from",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp of the oldest of the late results this one is the "
            "newest of; NULL for one sent in time",
        ),
    )
    op.add_column(
        "alert_decision_queue",
        sa.Column(
            "agent_id",
            sa.Uuid(),
            nullable=True,
            comment="The agent whose other results it waits for; NULL for one "
            "decided at once",
        ),
    )
    op.create_index(
        "ix_alert_decision_queue_agent",
        "alert_decision_queue",
        ["agent_id", "check_id"],
        postgresql_where=sa.text("agent_id IS NOT NULL"),
    )
    op.create_table(
        "agent_backlogs",
        sa.Column(
            "agent_id",
            sa.Uuid(),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The agent",
        ),
        sa.Column(
            "since",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When it first said that more was to follow, this time",
        ),
        sa.Column(
            "more_until",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Until when its results wait for the rest; NULL once it has "
            "sent it all",
        ),
        sa.Column(
            "late_until",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="Until when its newest late result of a check waits for a "
            "newer one",
        ),
    )


def downgrade() -> None:
    op.drop_table("agent_backlogs")
    op.drop_index("ix_alert_decision_queue_agent", "alert_decision_queue")
    op.drop_column("alert_decision_queue", "agent_id")
    op.drop_column("alert_decision_queue", "late_from")
