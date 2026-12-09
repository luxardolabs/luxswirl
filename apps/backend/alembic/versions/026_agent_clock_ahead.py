"""agent_clock_ahead — how far ahead an agent's clock was when a result was refused.

A report refuses a result timestamped more than five minutes past the server's
clock. The agent row keeps the newest refused result's lead in seconds and
when it was refused, so the agents page can warn that the agent's clock is
fast; a later report that refuses none and inserts a result stamped after
the lead was seen, within a minute of the server's clock, clears both.

NULL while no result of the agent is refused as in the future.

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
            # A result may be stamped as late as the year 9999.
            sa.BigInteger(),
            nullable=True,
            comment="Seconds the newest result refused as in the future was ahead",
        ),
    )
    op.add_column(
        "agents",
        sa.Column(
            "clock_ahead_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When a result was last refused as in the future",
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "clock_ahead_at")
    op.drop_column("agents", "clock_ahead_seconds")
