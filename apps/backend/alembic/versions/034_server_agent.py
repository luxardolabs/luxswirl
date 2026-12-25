"""server_agent — the agent row that owns what the server itself watches.

A check and its results name an agent. The ones no agent runs are owned by one
built-in row, marked by `agents.is_server` and made when first needed. It is
stored as disabled, so no key, job or selector ever reaches it, and an earlier
release reads it as a disabled agent.

Revision ID: 5d2c9b7e4f13
Revises: c81e4f7a2d90
Create Date: 2026-12-25

"""

import sqlalchemy as sa
from alembic import op

revision = "5d2c9b7e4f13"
down_revision = "c81e4f7a2d90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "is_server",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether this is the built-in row that owns what the server watches",
        ),
    )
    op.create_index(
        "uq_agents_is_server",
        "agents",
        ["is_server"],
        unique=True,
        postgresql_where=sa.text("is_server"),
    )


def downgrade() -> None:
    op.drop_index("uq_agents_is_server", table_name="agents")
    op.drop_column("agents", "is_server")
