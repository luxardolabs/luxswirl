"""late_results — queued results that wait for the rest of their agent's.

An agent that was cut off sends what it stored once it is back. Until it says that it
has sent it all, its results wait for each other (`agent_id`, `due_at`), and its newest
late result of a check says where the late ones begin (`late_from`), so an outage that
was over when it arrived is not told.

All are NULL for every result queued before, and for one an earlier release queues:
those are decided at once, as before.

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
            "due_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the result is decided if its agent says no more; NULL for "
            "at once",
        ),
    )
    op.add_column(
        "alert_decision_queue",
        sa.Column(
            "agent_id",
            sa.Uuid(),
            nullable=True,
            comment="The agent a waiting result waits for; NULL for one that does "
            "not wait",
        ),
    )
    op.create_index(
        "ix_alert_decision_queue_waiting",
        "alert_decision_queue",
        ["agent_id"],
        postgresql_where=sa.text("due_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_alert_decision_queue_waiting", "alert_decision_queue")
    op.drop_column("alert_decision_queue", "agent_id")
    op.drop_column("alert_decision_queue", "due_at")
    op.drop_column("alert_decision_queue", "late_from")
