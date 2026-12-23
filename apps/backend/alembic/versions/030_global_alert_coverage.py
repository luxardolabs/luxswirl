"""global_alert_coverage — hold back the outages a global alert finds at the upgrade.

An enabled global alert covers every check its filters match, with or without a
mapping row. A check it had no row for may already be down when it comes under
the alert here, and telling of every such outage at once would bury what is new.

`alert_check_mappings.held_since` marks those pairs. For a status or latency
alert, a pair whose outage or breach the alert would have told of already: it
tells nothing of the check until that ends, which clears the mark. For a silence
alert (no_data, agent_offline), every pair it had no row for: a silence that
began before the mark is not told of, a later one is. An alert on expiring
certificates is not held: it tells of what is still ahead. A disabled alert is
not either: enabling one is an operator's act.

Adding a nullable column rewrites nothing. Each check costs one index probe per
alert (check_results' unique (check_id, timestamp)), never a scan of the results.

Revision ID: 6d2f8c4b1e57
Revises: 4e8b1d7c2a90
Create Date: 2026-12-22

"""

import sqlalchemy as sa
from alembic import op

revision = "6d2f8c4b1e57"
down_revision = "4e8b1d7c2a90"
branch_labels = None
depends_on = None

_INSERT = (
    "INSERT INTO alert_check_mappings (id, alert_id, check_id, is_enabled, held_since) "
    "SELECT gen_random_uuid(), :alert_id, c.id, true, now() FROM checks c "
)
_ON_CONFLICT = " ON CONFLICT ON CONSTRAINT uq_alert_check DO NOTHING"
# A whole streak of failures, newest first: the alert has told of this outage.
_FAILING = (
    "CROSS JOIN LATERAL ("
    "SELECT count(*) AS n, bool_and(NOT r.success) AS failing FROM ("
    "SELECT success FROM check_results WHERE check_id = c.id "
    "ORDER BY timestamp DESC LIMIT :streak) r"
    ") recent WHERE recent.n = :streak AND recent.failing"
)
# Its newest latency meets the comparison. Looked for within a day, so a check
# that only times out is not searched to its first result.
_BREACHING = (
    "CROSS JOIN LATERAL ("
    "SELECT latency_ms FROM check_results WHERE check_id = c.id "
    "AND latency_ms IS NOT NULL AND timestamp > now() - interval '1 day' "
    "ORDER BY timestamp DESC LIMIT 1"
    ") newest WHERE newest.latency_ms {operator} CAST(:value AS double precision)"
)
_OPERATORS = {">": ">", ">=": ">=", "<": "<", "<=": "<=", "==": "="}


def _streak(config: dict[str, object]) -> int:
    value = config.get("consecutive_failures", 1)
    return value if isinstance(value, int) and value > 0 else 1


def _value(config: dict[str, object]) -> float | None:
    value = config.get("value")
    if not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def upgrade() -> None:
    op.add_column(
        "alert_check_mappings",
        sa.Column(
            "held_since",
            sa.DateTime(timezone=True),
            nullable=True,
            comment=(
                "The alert came to cover the check while it was already down: that "
                "outage is not announced. NULL once it ends"
            ),
        ),
    )
    connection = op.get_bind()
    alerts = connection.execute(
        sa.text(
            "SELECT id, trigger_type, trigger_config FROM alerts "
            "WHERE is_global AND is_enabled AND deleted_at IS NULL"
        ).columns(id=sa.Uuid(), trigger_type=sa.String(), trigger_config=sa.JSON())
    ).all()
    for alert_id, trigger_type, stored in alerts:
        config = stored if isinstance(stored, dict) else {}
        values: dict[str, object] = {"alert_id": alert_id}
        if trigger_type in ("status_change", "repeated_failure"):
            found = _FAILING
            values["streak"] = _streak(config)
        elif trigger_type == "threshold":
            operator = _OPERATORS.get(str(config.get("operator", ">")))
            value = _value(config)
            if operator is None or value is None:
                continue
            found = _BREACHING.format(operator=operator)
            values["value"] = value
        elif trigger_type in ("no_data", "agent_offline"):
            found = "WHERE true"
        else:
            continue
        connection.execute(sa.text(_INSERT + found + _ON_CONFLICT), values)


def downgrade() -> None:
    op.drop_column("alert_check_mappings", "held_since")
