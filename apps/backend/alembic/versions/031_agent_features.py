"""agent_features — what each agent says it can do.

An agent names its features with every heartbeat (`AGENT_FEATURES`,
apps/shared/agent_protocol.py), so the server hands a check that needs one only to
an agent that has it. NULL until an agent's next heartbeat: it has named none.

Revision ID: a7c3e91d5f28
Revises: 6d2f8c4b1e57
Create Date: 2026-12-23

"""

import sqlalchemy as sa
from alembic import op

revision = "a7c3e91d5f28"
down_revision = "6d2f8c4b1e57"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "features",
            sa.ARRAY(sa.String()),
            nullable=True,
            comment="What the agent said at its last heartbeat it can do (AGENT_FEATURES)",
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "features")
