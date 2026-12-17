"""check_result_error_kind — the kind of failure the agent named a result.

`error_kind` holds a `CheckFailureKind` value (apps/shared/check_error.py), read
leniently: a value this server does not know reads as none. `error_type` keeps
the six categories every release reads (`CheckErrorType`), so a server rolled
back to an earlier release still reads every row. NULL for every stored result:
no agent named its failures before.

Revision ID: 4e8b1d7c2a90
Revises: 9c4f2a6d8e13
Create Date: 2026-12-17

"""

import sqlalchemy as sa
from alembic import op

revision = "4e8b1d7c2a90"
down_revision = "9c4f2a6d8e13"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "check_results",
        sa.Column(
            "error_kind",
            sa.String(100),
            nullable=True,
            comment="The failure's kind as the agent named it (CheckFailureKind)",
        ),
    )


def downgrade() -> None:
    op.drop_column("check_results", "error_kind")
