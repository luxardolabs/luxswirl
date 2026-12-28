"""accepted_findings — what the Alerting page finds and an editor chose to leave so.

One row at most for each kind of finding. An earlier release knows nothing of it and
shows the findings again.

Revision ID: 5e0c7a92d4b8
Revises: 9b27e4d1a6c3
Create Date: 2026-12-28

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "5e0c7a92d4b8"
down_revision = "9b27e4d1a6c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "accepted_findings",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key"),
        sa.Column(
            "finding",
            sa.String(50),
            nullable=False,
            unique=True,
            comment="What was found (uncovered_checks, missing_check_down, missing_agent_offline, missing_no_data, missing_certificate, missing_platform_health)",
        ),
        sa.Column(
            "check_ids",
            postgresql.ARRAY(sa.Uuid()),
            nullable=False,
            comment="The checks accepted as covered by no alert (empty for a missing alert)",
        ),
        sa.Column(
            "accepted_by",
            sa.String(255),
            nullable=False,
            comment="The username of who accepted it",
        ),
        sa.Column(
            "accepted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When it was accepted",
        ),
    )


def downgrade() -> None:
    op.drop_table("accepted_findings")
