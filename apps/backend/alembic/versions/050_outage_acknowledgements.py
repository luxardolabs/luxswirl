"""outage_acknowledgements — who said that they are on an outage, and when.

A release before this one knows nothing of the table, and works out every outage as it
did. The downgrade drops it.

Revision ID: a7c05e1d94b3
Revises: c5d81f3e7a24
Create Date: 2026-12-28

"""

import sqlalchemy as sa
from alembic import op

revision = "a7c05e1d94b3"
down_revision = "c5d81f3e7a24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "outage_acknowledgements",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key"),
        sa.Column(
            "check_id",
            sa.Uuid(),
            sa.ForeignKey("checks.id", ondelete="CASCADE"),
            nullable=False,
            comment="The check that is down",
        ),
        sa.Column(
            "failed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="A failure of the outage: its newest when it was acknowledged",
        ),
        sa.Column(
            "acknowledged_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When it was acknowledged",
        ),
        sa.Column(
            "acknowledged_by",
            sa.String(255),
            nullable=False,
            comment="Username of who did, kept when the user is gone",
        ),
    )
    op.create_index(
        "idx_outage_acknowledgements_check",
        "outage_acknowledgements",
        ["check_id", "failed_at"],
    )


def downgrade() -> None:
    op.drop_table("outage_acknowledgements")
