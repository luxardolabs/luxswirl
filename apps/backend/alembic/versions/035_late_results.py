"""late_results — a queued result its agent could not send in time.

An agent that was cut off sends what it stored once it is back. Its newest result of a
check is queued with where the late ones begin (`late_from`) and waits until `due_at`
for a newer one, so an outage that was over when it arrived is not told.

Both are NULL for every result queued before, and for one an earlier release queues:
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
            comment="When a late result is decided if no newer one has arrived; "
            "NULL for one sent in time",
        ),
    )


def downgrade() -> None:
    op.drop_column("alert_decision_queue", "due_at")
    op.drop_column("alert_decision_queue", "late_from")
