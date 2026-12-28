"""pg_stat_statements — the figures behind the Database Health page's slowest statements.

A database that refuses the extension (a role that is no superuser, a server without the
module) is migrated all the same, and the page says what to do.

The downgrade leaves the extension, which may be the operator's own and which the earlier
release runs with, and takes the server's own note of when the figures were started afresh.

Revision ID: c5d81f3e7a24
Revises: 9b27e4d1a6c3
Create Date: 2026-12-28

"""

import sqlalchemy as sa
from alembic import op

revision = "c5d81f3e7a24"
down_revision = "9b27e4d1a6c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
        EXCEPTION WHEN OTHERS THEN
            RAISE WARNING 'pg_stat_statements was not created: %', SQLERRM;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM settings WHERE key = 'database.statements_counted_since'")
    )
