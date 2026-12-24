"""agent_clock_behind — how far behind the server an agent's clock runs.

Each report carries the agent's clock as it sent it; how far that is behind the
server's as it arrives is kept on the agent row (`app/core/clock_lead.py`,
`next_clock_lag`), so the age of a result it stamped is read by the server's
clock. NULL while the clock is not behind, and until an agent's next report.

A notification row says apart from its status whether anybody received it, or
may have (`notification_logs.reached`): an email some of its recipients were
refused, a request whose answer never came. NULL on every row stored before,
whose status says it.

A decision cursor's comment says whose results it is moved by: the agents that
run the check.

Revision ID: b3f6d20c9a47
Revises: a7c3e91d5f28
Create Date: 2026-12-23

"""

import sqlalchemy as sa
from alembic import op

revision = "b3f6d20c9a47"
down_revision = "a7c3e91d5f28"
branch_labels = None
depends_on = None

_CURSOR = "Timestamp of the newest decided result of an agent that runs the check"
_CURSOR_BEFORE = (
    "Timestamp of the newest result whose alerts are decided: a result "
    "no newer is stale and never decided"
)


def _comment_cursor(comment: str, before: str) -> None:
    op.alter_column(
        "alert_decision_cursors",
        "decided_through",
        existing_type=sa.DateTime(timezone=True),
        existing_nullable=False,
        comment=comment,
        existing_comment=before,
    )


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "clock_behind_seconds",
            # A report may be stamped as early as the year 1.
            sa.BigInteger(),
            nullable=True,
            comment="Seconds the agent's clock is behind the server's; NULL when it is not",
        ),
    )
    op.add_column(
        "notification_logs",
        sa.Column(
            "reached",
            sa.Boolean(),
            nullable=True,
            comment="True once an attempt was received by somebody, or may have been; NULL when none was, and on a row an older release sent",
        ),
    )
    _comment_cursor(_CURSOR, _CURSOR_BEFORE)


def downgrade() -> None:
    _comment_cursor(_CURSOR_BEFORE, _CURSOR)
    op.drop_column("notification_logs", "reached")
    op.drop_column("agents", "clock_behind_seconds")
