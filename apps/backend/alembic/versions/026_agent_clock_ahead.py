"""agent_clock_ahead — an agent's clock lead, and the results lost to it.

Two signals on the agent row. Each report carries the agent's clock as it sent
it; its lead over the server's clock puts the agent in a clock state, OK, FAST
or REFUSING (`app/core/clock_lead.py`), kept as the lead in seconds and the time
of the last change of state (`clock_ahead_seconds`, `clock_ahead_at`; NULL
while OK), the state read back from the lead. Apart from it, every result the
server refuses as stamped more than five minutes ahead is counted
(`future_refused_count`, 0 for every agent at first) with the time of the last
refusal (`last_future_refusal_at`), so the agents page shows lost results
whatever the clock says now.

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
    op.add_column(
        "agents",
        sa.Column(
            "future_refused_count",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
            comment="Results refused as stamped more than 5 minutes ahead of the server",
        ),
    )
    op.add_column(
        "agents",
        sa.Column(
            "last_future_refusal_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When a result was last refused as stamped ahead",
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "last_future_refusal_at")
    op.drop_column("agents", "future_refused_count")
    op.drop_column("agents", "clock_ahead_at")
    op.drop_column("agents", "clock_ahead_seconds")
