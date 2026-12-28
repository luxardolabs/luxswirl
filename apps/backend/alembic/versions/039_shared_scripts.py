"""shared scripts — one synthetic script that several checks run.

`shared_scripts` holds each by name, and `checks.script_id` names the one a check runs
in place of a script of its own. Every check there is keeps its own.

The downgrade writes a shared script's code into each check that runs it, since an
earlier release knows of none. One that takes parameters fails there, saying so.

Revision ID: 6d18e5a3f720
Revises: 2b7f90c4d1e8
Create Date: 2026-12-27

"""

import sqlalchemy as sa
from alembic import op

revision = "6d18e5a3f720"
down_revision = "2b7f90c4d1e8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "shared_scripts",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key"),
        sa.Column(
            "name",
            sa.String(64),
            nullable=False,
            unique=True,
            comment="What checks refer to it by; never changed",
        ),
        sa.Column(
            "description",
            sa.String(1000),
            nullable=True,
            comment="What it checks, and the parameters it takes",
        ),
        sa.Column(
            "script_code",
            sa.Text(),
            nullable=False,
            comment="Python script code (Playwright async)",
        ),
        sa.Column("created_by", sa.String(255), nullable=True, comment="Who made it"),
        sa.Column(
            "updated_by", sa.String(255), nullable=True, comment="Who last changed it"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
            comment="Timestamp when record was created",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
            comment="Timestamp when record was last updated",
        ),
    )
    op.add_column(
        "checks",
        sa.Column(
            "script_id",
            sa.Uuid(),
            sa.ForeignKey("shared_scripts.id", ondelete="RESTRICT"),
            nullable=True,
            comment="Shared script a synthetic check runs in place of one of its own",
        ),
    )
    op.create_index("idx_checks_script_id", "checks", ["script_id"])


def downgrade() -> None:
    # The code each check runs goes with it, so that none is left with no script. One
    # given its own on an earlier release, whose link that release left, keeps it.
    op.execute(
        "UPDATE checks SET script_code = shared_scripts.script_code "
        "FROM shared_scripts WHERE shared_scripts.id = checks.script_id "
        "AND checks.script_code IS NULL AND checks.check_type = 'synthetic'"
    )
    op.drop_index("idx_checks_script_id", table_name="checks")
    op.drop_column("checks", "script_id")
    op.drop_table("shared_scripts")
