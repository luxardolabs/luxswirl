"""latency_limits — a check's own latency limits.

Past `latency_warn_ms` a check that is up is drawn as degraded; past `latency_fail_ms`
its agent reports the run as failed. Both are NULL for every check there is, which
judges none by its latency.

Revision ID: 41c7a2e95b08
Revises: 6d18e5a3f720
Create Date: 2026-12-26

"""

import sqlalchemy as sa
from alembic import op

revision = "41c7a2e95b08"
down_revision = "6d18e5a3f720"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "checks",
        sa.Column(
            "latency_warn_ms",
            sa.Integer(),
            nullable=True,
            comment="Latency past which the check, though up, is degraded (NULL = none)",
        ),
    )
    op.add_column(
        "checks",
        sa.Column(
            "latency_fail_ms",
            sa.Integer(),
            nullable=True,
            comment="Latency past which the agent reports a run as failed (NULL = none)",
        ),
    )


def downgrade() -> None:
    op.drop_column("checks", "latency_fail_ms")
    op.drop_column("checks", "latency_warn_ms")
