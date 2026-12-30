"""agents.depends_on_check_id — the check an agent's silence is held back for.

Empty for every agent. An earlier release ignores it, and tells each silence.

Revision ID: 3b8f20c6d9e1
Revises: c8b05e2d9f41
Create Date: 2026-12-29

"""

import sqlalchemy as sa
from alembic import op

revision = "3b8f20c6d9e1"
down_revision = "c8b05e2d9f41"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "depends_on_check_id",
            sa.Uuid(),
            nullable=True,
            comment="Parent check: the agent's silence is not told while it is down",
        ),
    )
    op.create_foreign_key(
        "fk_agents_depends_on_check_id",
        "agents",
        "checks",
        ["depends_on_check_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("idx_agents_depends_on_check_id", "agents", ["depends_on_check_id"])


def downgrade() -> None:
    op.drop_index("idx_agents_depends_on_check_id", table_name="agents")
    op.drop_constraint("fk_agents_depends_on_check_id", "agents", type_="foreignkey")
    op.drop_column("agents", "depends_on_check_id")
