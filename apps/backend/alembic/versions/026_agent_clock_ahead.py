"""agent_clock_ahead — how far ahead of the server's an agent's clock is.

Each report carries the agent's clock as it sent it; its lead over the
server's clock (or that of a result refused as in the future) puts the agent
in a clock state: OK, FAST or REFUSING (`app/core/clock_lead.py`). The agent
row keeps the lead in seconds and the time of the last change of state, so the
agents page can warn that the agent's clock is fast, and whether its results
may be lost; the state is read back from the lead.

NULL while the agent's clock is OK.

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
            comment="Seconds the agent's clock was ahead when its clock state last changed",
        ),
    )
    op.add_column(
        "agents",
        sa.Column(
            "clock_ahead_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the agent's clock state last changed",
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "clock_ahead_at")
    op.drop_column("agents", "clock_ahead_seconds")
