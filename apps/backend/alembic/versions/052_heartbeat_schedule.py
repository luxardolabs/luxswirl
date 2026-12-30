"""heartbeats.schedule — the times a job runs at, in place of "every N".

Empty for every heartbeat there is. An earlier release ignores it, and waits for the
job as long as its next runs are apart at most (`checks.interval_seconds`).

Revision ID: 6e1f4a9b7c25
Revises: 3b8f20c6d9e1
Create Date: 2026-12-30

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "6e1f4a9b7c25"
down_revision = "3b8f20c6d9e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "heartbeats",
        sa.Column(
            "schedule",
            postgresql.JSONB(),
            nullable=True,
            comment="When the job runs: type, lines, time_zone (NULL = every interval)",
        ),
    )


def downgrade() -> None:
    op.drop_column("heartbeats", "schedule")
