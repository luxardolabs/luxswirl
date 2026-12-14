"""check_names_unique_per_agent — one check of a name on each agent.

An import merges by name and the Prometheus series name a check by its agent and
name, so two checks of one agent never share a name: `uq_checks_agent_id_display_name`.
Checks that already share one keep the oldest (by `created_at`, then id) as it is;
each other is numbered as bulk names are (`_check_bulk_names.unused_name`): a
number already on the name is replaced, the next unused ` (N)` from 2 is added,
cut to 255 characters. The agents of renamed checks are stamped, so each fetches
its checks again.

Revision ID: 7b3e0c91a5f2
Revises: 4d9a7739e450
Create Date: 2026-12-14

"""

import sqlalchemy as sa
from alembic import op

revision = "7b3e0c91a5f2"
down_revision = "4d9a7739e450"
branch_labels = None
depends_on = None

_NUMBER_DUPLICATES = r"""
DO $$
DECLARE
    r record;
    base text;
    n integer;
    suffix text;
    candidate text;
BEGIN
    FOR r IN
        SELECT id, agent_id, display_name
        FROM (
            SELECT id, agent_id, display_name,
                   row_number() OVER (
                       PARTITION BY agent_id, display_name ORDER BY created_at, id
                   ) AS rn
            FROM checks
        ) ranked
        WHERE rn > 1
        ORDER BY agent_id, display_name, rn
    LOOP
        base := regexp_replace(r.display_name, ' \(\d{1,6}\)$', '');
        n := 1;
        LOOP
            n := n + 1;
            suffix := ' (' || n || ')';
            candidate := left(base, 255 - length(suffix)) || suffix;
            EXIT WHEN NOT EXISTS (
                SELECT 1 FROM checks
                WHERE agent_id = r.agent_id AND display_name = candidate
            );
        END LOOP;
        UPDATE checks SET display_name = candidate WHERE id = r.id;
        UPDATE agents SET checks_updated_at = now() WHERE id = r.agent_id;
    END LOOP;
END $$;
"""


def number_duplicates(connection: sa.Connection) -> None:
    """Give every check that shares its agent and name with an older one a
    numbered name of its own."""
    connection.execute(sa.text(_NUMBER_DUPLICATES))


def upgrade() -> None:
    number_duplicates(op.get_bind())
    op.create_unique_constraint(
        "uq_checks_agent_id_display_name", "checks", ["agent_id", "display_name"]
    )


def downgrade() -> None:
    # The numbered names stay: nothing records which were renamed.
    op.drop_constraint("uq_checks_agent_id_display_name", "checks", type_="unique")
