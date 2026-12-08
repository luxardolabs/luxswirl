"""soft_delete_asset_column — deleted_at as the soft-delete asset declares it.

Alert and NotificationProvider now take `deleted_at` from the emitted
soft-delete mixin (`app/db/soft_delete.py`), which declares the column with no
comment. The column itself is unchanged (nullable timestamptz); only the
comment the old in-repo mixin wrote goes, so the schema matches the models.

Revision ID: 5c1e9a7b2d40
Revises: 8d2f6a4c1b37
Create Date: 2026-12-08

"""

import sqlalchemy as sa
from alembic import op

revision = "5c1e9a7b2d40"
down_revision = "8d2f6a4c1b37"
branch_labels = None
depends_on = None

OLD_COMMENT = "Timestamp when record was soft-deleted (NULL if active)"
TABLES = ("alerts", "notification_providers")


def upgrade() -> None:
    for table in TABLES:
        op.alter_column(
            table,
            "deleted_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=True,
            existing_comment=OLD_COMMENT,
            comment=None,
        )


def downgrade() -> None:
    for table in TABLES:
        op.alter_column(
            table,
            "deleted_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=True,
            comment=OLD_COMMENT,
        )
