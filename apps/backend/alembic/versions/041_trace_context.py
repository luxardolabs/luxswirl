"""trace_context — a trace goes on from a result to its notification's delivery.

A result's alerts are decided by one worker and its notifications sent by another, each
later than the report that brought it. The trace is kept beside the row each waits in
(a W3C `traceparent`), so both go on with it.

Both columns are NULL while nothing is traced, for every row there already, and for one an
earlier release writes: its decision and its delivery are then traces of their own.

Revision ID: c41d7e92a6b5
Revises: 41c7a2e95b08
Create Date: 2026-12-27

"""

import sqlalchemy as sa
from alembic import op

revision = "c41d7e92a6b5"
down_revision = "41c7a2e95b08"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "alert_decision_queue",
        sa.Column(
            "traceparent",
            sa.String(55),
            nullable=True,
            comment="The trace its decision goes on with (W3C traceparent); NULL while "
            "nothing is traced",
        ),
    )
    op.add_column(
        "notification_logs",
        sa.Column(
            "traceparent",
            sa.String(55),
            nullable=True,
            comment="The trace it was decided in (W3C traceparent); NULL while nothing "
            "is traced",
        ),
    )


def downgrade() -> None:
    op.drop_column("notification_logs", "traceparent")
    op.drop_column("alert_decision_queue", "traceparent")
