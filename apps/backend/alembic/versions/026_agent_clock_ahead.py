"""agent_clock_ahead — an agent's clock lead, and the results lost to it.

Two signals on the agent row. Each report carries the agent's clock as it sent
it; its lead over the server's clock puts the agent in a clock state, OK, FAST
or REFUSING (`app/core/clock_lead.py`), kept as the lead in seconds and the time
of the last change of state (`clock_ahead_seconds`, `clock_ahead_at`; NULL
while OK), the state read back from the lead. Apart from it, every result the
server refuses as stamped more than five minutes ahead is counted
once by its id (`refused_future_results`, unique per agent, so a report sent
again counts nothing) and per episode (`future_refused_count`, 0 for every
agent at first, restarting with a refusal more than a day after the last;
`future_refused_since` when the episode began, `last_future_refusal_at` its
last refusal), so the agents page shows lost results whatever the clock says
now.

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
            "future_refused_since",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the agent's current episode of refusals began",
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

    op.create_table(
        "refused_future_results",
        sa.Column(
            "agent_id",
            sa.Uuid(),
            nullable=False,
            comment="The agent that sent the result",
        ),
        sa.Column(
            "result_id",
            sa.Uuid(),
            nullable=False,
            comment=(
                "The result's id as the agent sent it, or one derived from its "
                "check and timestamp when it sent none"
            ),
        ),
        sa.Column(
            "refused_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When the result was refused",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.id"],
            name=op.f("fk_refused_future_results_agent_id_agents"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "agent_id", "result_id", name=op.f("pk_refused_future_results")
        ),
    )
    op.create_index(
        "idx_refused_future_results_refused_at",
        "refused_future_results",
        ["refused_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_refused_future_results_refused_at", table_name="refused_future_results"
    )
    op.drop_table("refused_future_results")
    op.drop_column("agents", "last_future_refusal_at")
    op.drop_column("agents", "future_refused_since")
    op.drop_column("agents", "future_refused_count")
    op.drop_column("agents", "clock_ahead_at")
    op.drop_column("agents", "clock_ahead_seconds")
