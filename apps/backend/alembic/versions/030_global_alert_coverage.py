"""global_alert_coverage — hold back the outages a global alert finds at the upgrade.

An enabled global alert covers every check its filters match, with or without a
mapping row. A check it had no row for may already be down when it comes under
the alert here, and telling of every such outage at once would bury what is new.

`alert_holds` names those pairs. For a status or latency alert, a pair whose
outage or breach the alert would have told of already: it tells nothing of the
check until that ends, which deletes the hold. For a silence alert (no_data,
agent_offline), every pair it had no row for: a silence that began before the
hold is not told of, a later one is. An alert on expiring certificates is not
held: it tells of what is still ahead. A disabled alert is not either: enabling
one is an operator's act.

A check is down while any agent that runs it is failing, so a check with a
selector is judged by each active agent's own newest results. One that no longer
runs it can hold back a check that is up: its next result ends that.

The server that runs during the upgrade keeps running: it knows nothing of a new
table, where a mapping row would have it notify of all of this at once. The
holds are found before any lock is taken, each check by index probes and never a
scan of its results; `alerts` and `checks` are locked against writes only while
the foreign keys are added, last.

The downgrade drops the holds. It gives each enabled global alert a mapping row
for the checks made after it, as the older release does when it makes a check:
one made since the upgrade has none, and would be left unwatched. A pair held
back is left without, as it was before the upgrade.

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

# The most failures in a row an alert may ask for: a stored value past it is
# held to it, so no stored number can have a check's whole history read.
_MAX_STREAK = 100

_INSERT = "INSERT INTO alert_holds (alert_id, check_id, held_since) "
_NO_ROW = (
    "NOT EXISTS (SELECT 1 FROM alert_check_mappings m "
    "WHERE m.alert_id = a.id AND m.check_id = {check}.id)"
)
# Who runs each check: its agent, or any active agent for one placed by a
# selector.
_RUNNERS = (
    "WITH runners AS ("
    "SELECT id, agent_id FROM checks WHERE assignment_mode = 'manual' "
    "UNION ALL "
    "SELECT c.id, g.id FROM checks c CROSS JOIN agents g "
    "WHERE c.assignment_mode <> 'manual' AND g.approval_status = 'active') "
)
# How many failures in a row each check ends on, by the agent with the most. An
# alert that asks for no more than that has told of the outage.
_FAILING = (
    _INSERT
    + _RUNNERS
    + ", streaks AS MATERIALIZED (SELECT r.id, max(s.failures) AS failures "
    "FROM runners r CROSS JOIN LATERAL ("
    "SELECT count(*) FILTER (WHERE NOT seen_up) AS failures FROM ("
    "SELECT bool_or(success) OVER (ORDER BY timestamp DESC) AS seen_up FROM ("
    "SELECT success, timestamp FROM check_results "
    "WHERE agent_id = r.agent_id AND check_id = r.id "
    "ORDER BY timestamp DESC LIMIT :longest) newest) told) s "
    "GROUP BY r.id HAVING max(s.failures) > 0) "
    "SELECT a.id, s.id, now() FROM streaks s "
    "JOIN unnest(CAST(:alert_ids AS uuid[]), CAST(:streaks AS integer[])) "
    "AS a(id, streak) ON s.failures >= a.streak "
    "WHERE " + _NO_ROW.format(check="s")
)
# An agent's newest latency meets the comparison. Looked for within a day, so a
# check that only times out is not searched to its first result.
_BREACHING = (
    _INSERT
    + _RUNNERS
    + "SELECT DISTINCT a.id, r.id, now() FROM runners r CROSS JOIN LATERAL ("
    "SELECT latency_ms FROM check_results "
    "WHERE agent_id = r.agent_id AND check_id = r.id "
    "AND latency_ms IS NOT NULL AND timestamp > now() - interval '1 day' "
    "ORDER BY timestamp DESC LIMIT 1"
    ") newest CROSS JOIN (SELECT CAST(:alert_id AS uuid) AS id) a "
    "WHERE newest.latency_ms {operator} CAST(:value AS double precision) "
    "AND " + _NO_ROW.format(check="r")
)
_EVERY_PAIR = (
    _INSERT + "SELECT a.id, c.id, now() FROM checks c "
    "CROSS JOIN unnest(CAST(:alert_ids AS uuid[])) AS a(id) "
    "WHERE " + _NO_ROW.format(check="c")
)
_OPERATORS = {">": ">", ">=": ">=", "<": "<", "<=": "<=", "==": "="}


def _streak(config: dict[str, object]) -> int:
    value = config.get("consecutive_failures", 1)
    return min(value, _MAX_STREAK) if isinstance(value, int) and value > 0 else 1


def _value(config: dict[str, object]) -> float | None:
    value = config.get("value")
    if not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _hold() -> None:
    """Fill `alert_holds` from what is stored now."""
    connection = op.get_bind()
    alerts = connection.execute(
        sa.text(
            "SELECT id, trigger_type, trigger_config FROM alerts "
            "WHERE is_global AND is_enabled AND deleted_at IS NULL"
        ).columns(id=sa.Uuid(), trigger_type=sa.String(), trigger_config=sa.JSON())
    ).all()
    streaks: dict[object, int] = {}
    silence: list[object] = []
    for alert_id, trigger_type, stored in alerts:
        config = stored if isinstance(stored, dict) else {}
        if trigger_type in ("status_change", "repeated_failure"):
            streaks[alert_id] = _streak(config)
        elif trigger_type in ("no_data", "agent_offline"):
            silence.append(alert_id)
        elif trigger_type == "threshold":
            operator = _OPERATORS.get(str(config.get("operator", ">")))
            value = _value(config)
            if operator is not None and value is not None:
                connection.execute(
                    sa.text(_BREACHING.format(operator=operator)),
                    {"alert_id": alert_id, "value": value},
                )
    if streaks:
        connection.execute(
            sa.text(_FAILING),
            {
                "alert_ids": list(streaks),
                "streaks": list(streaks.values()),
                "longest": max(streaks.values()),
            },
        )
    if silence:
        connection.execute(sa.text(_EVERY_PAIR), {"alert_ids": silence})


def upgrade() -> None:
    op.create_table(
        "alert_holds",
        sa.Column("alert_id", sa.Uuid(), nullable=False, comment="The global alert"),
        sa.Column(
            "check_id",
            sa.Uuid(),
            nullable=False,
            comment="The check it came to cover while already down",
        ),
        sa.Column(
            "held_since",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When the alert came to cover the check",
        ),
        sa.PrimaryKeyConstraint("alert_id", "check_id", name="pk_alert_holds"),
    )
    _hold()
    op.create_index("idx_alert_holds_check", "alert_holds", ["check_id"])
    # From here no alert or check is written until this commits, so none of a
    # hold's own goes missing between the two statements.
    op.execute("LOCK TABLE alerts, checks IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        "DELETE FROM alert_holds h WHERE NOT EXISTS "
        "(SELECT 1 FROM checks c WHERE c.id = h.check_id) "
        "OR NOT EXISTS (SELECT 1 FROM alerts a WHERE a.id = h.alert_id)"
    )
    for column, table in (("alert_id", "alerts"), ("check_id", "checks")):
        op.create_foreign_key(
            f"fk_alert_holds_{column}_{table}",
            "alert_holds",
            table,
            [column],
            ["id"],
            ondelete="CASCADE",
        )


def downgrade() -> None:
    op.execute(
        "INSERT INTO alert_check_mappings (id, alert_id, check_id, is_enabled) "
        "SELECT gen_random_uuid(), a.id, c.id, true FROM alerts a "
        "JOIN checks c ON c.created_at >= a.created_at "
        "WHERE a.is_global AND a.is_enabled AND a.deleted_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM alert_holds h "
        "WHERE h.alert_id = a.id AND h.check_id = c.id) "
        "ON CONFLICT ON CONSTRAINT uq_alert_check DO NOTHING"
    )
    op.drop_table("alert_holds")
