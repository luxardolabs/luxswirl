"""agents.server_watch — how an agent watches this server, as its heartbeat said it.

Empty for every agent. An earlier release ignores it, and leaves what a newer one wrote
until the agent's next heartbeat to a newer one again.

Revision ID: b7e20f5a3c94
Revises: e4a91d6c0b57
Create Date: 2026-12-31

"""

import sqlalchemy as sa
from alembic import op

revision = "b7e20f5a3c94"
down_revision = "e4a91d6c0b57"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "server_watch",
            sa.JSON(),
            nullable=True,
            comment="How the agent watches this server and tells of its outages (NULL = it does not)",
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "server_watch")
