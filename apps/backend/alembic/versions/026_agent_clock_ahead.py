"""agent_clock_ahead — how far ahead of the server's an agent's clock is.

Each report carries the agent's clock as it sent it. When that is more than a
minute ahead of the server's clock, the agent row keeps the lead in seconds
and when it was recorded, so the agents page can warn that the agent's clock
is fast before (and while) its results are refused as in the future; a report
from a clock within a minute clears both.

NULL while the agent's clock is right.

Revision ID: 4d9a7739e450
Revises: 5c1e9a7b2d40
Create Date: 2026-12-09

"""

import sqlalchemy as sa
from alembic import op

revision = "4d9a7739e450"
down_revision = "5c1e9a7b2d40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "clock_ahead_seconds",
            # A report may be stamped as late as the year 9999.
            sa.BigInteger(),
            nullable=True,
            comment="Seconds the agent's clock was ahead of the server's at its last report",
        ),
    )
    op.add_column(
        "agents",
        sa.Column(
            "clock_ahead_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When that clock lead was recorded",
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "clock_ahead_at")
    op.drop_column("agents", "clock_ahead_seconds")
