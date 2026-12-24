"""global_alert_coverage — hold back the outages a global alert finds at the upgrade.

An enabled global alert covers every check its filters match, with or without a
mapping row. A check it had no row for may already be down when it comes under
the alert here, and telling of every such outage at once would bury what is new.

`alert_holds` names those pairs, only of a check the alert watches here: enabled,
run by an active agent, and matching the alert's filters by the rule the alerts
use. For a status or latency alert, a pair whose outage or breach the alert would
have told of already, held since the newest result of it: the server follows that
outage from there and tells of the next. For a silence alert (no_data,
agent_offline), every pair it had no row for: a silence that began before the
hold is not told of, a later one is. An alert on expiring certificates is not
held: it tells of what is still ahead. A disabled alert is not either: enabling
one is an operator's act.

A check is down while any agent that runs it is failing, so a check with a
selector is judged by each of its agents' own newest results.

The server that runs during the upgrade keeps running: it knows nothing of a new
table, where a mapping row would have it notify of all of this at once. The
holds are found before any lock is taken, each check by index probes and never a
scan of its results; `alerts` and `checks` are locked against writes only while
the foreign keys are added, last.

The downgrade drops the holds. It gives each global alert a mapping row for the
checks made after it, as the older release does when it makes a check: one made
since the upgrade has none, and would be left unwatched. A disabled alert gets
them too, so one muted for the maintenance watches those checks once it is
enabled again. A pair held back is left without, as it was before the upgrade.

Revision ID: 6d2f8c4b1e57
Revises: 4e8b1d7c2a90
Create Date: 2026-12-22

"""

import fnmatch
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from operator import eq, ge, gt, le, lt
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from alembic import op

revision = "6d2f8c4b1e57"
down_revision = "4e8b1d7c2a90"
branch_labels = None
depends_on = None

# The most failures in a row an alert may ask for: a stored value past it is
# held to it, so no stored number can have a check's whole history read.
_MAX_STREAK = 100

_CHECK_TYPES = frozenset(
    ("ping", "http", "tcp", "json", "dns", "mysql", "postgres", "synthetic")
)
_FILTERS = frozenset(("agent_ids", "check_types", "check_names", "tags"))
_COMPARE: dict[str, Callable[[float, float], bool]] = {
    ">": gt,
    ">=": ge,
    "<": lt,
    "<=": le,
    "==": eq,
}

# How many failures in a row each check ends on at each agent that runs it, and
# when the newest result was. An alert that asks for no more has told of it.
_FAILING = (
    "SELECT r.check_id, s.failures, s.newest "
    "FROM unnest(CAST(:check_ids AS uuid[]), CAST(:agent_ids AS uuid[])) "
    "AS r(check_id, agent_id) CROSS JOIN LATERAL ("
    "SELECT count(*) FILTER (WHERE NOT seen_up) AS failures, "
    "max(timestamp) AS newest FROM ("
    "SELECT timestamp, bool_or(success) OVER (ORDER BY timestamp DESC) AS seen_up "
    "FROM (SELECT success, timestamp FROM check_results "
    "WHERE agent_id = r.agent_id AND check_id = r.check_id "
    "ORDER BY timestamp DESC LIMIT :longest) newest) told) s WHERE s.failures > 0"
)
# Each running agent's newest latency. Looked for within a day, so a check that
# only times out is not searched to its first result.
_LATENCIES = (
    "SELECT r.check_id, newest.latency_ms, newest.timestamp "
    "FROM unnest(CAST(:check_ids AS uuid[]), CAST(:agent_ids AS uuid[])) "
    "AS r(check_id, agent_id) CROSS JOIN LATERAL ("
    "SELECT latency_ms, timestamp FROM check_results "
    "WHERE agent_id = r.agent_id AND check_id = r.check_id "
    "AND latency_ms IS NOT NULL AND timestamp > now() - interval '1 day' "
    "ORDER BY timestamp DESC LIMIT 1) newest"
)
_INSERT = (
    "INSERT INTO alert_holds (alert_id, check_id, held_since) "
    "SELECT :alert_id, h.check_id, coalesce(h.held_since, now()) "
    "FROM unnest(CAST(:check_ids AS uuid[]), CAST(:since AS timestamptz[])) "
    "AS h(check_id, held_since) WHERE NOT EXISTS "
    "(SELECT 1 FROM alert_check_mappings m "
    "WHERE m.alert_id = :alert_id AND m.check_id = h.check_id)"
)


@dataclass(frozen=True)
class _Check:
    """An enabled check, and the active agents it may run on."""

    id: UUID
    agent_id: UUID
    check_type: str
    display_name: str
    tags: frozenset[str]
    runners: tuple[UUID, ...]


def _texts(value: Any) -> list[str] | None:
    """`value` when it is a list of strings, else None."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return value


def _selected(selector: Any, name: str, tags: Sequence[str] | None) -> bool:
    """Whether an agent is in a check's selector: named, or with its tags. One
    that names agents by no list of strings is stored, but matches none."""
    if not isinstance(selector, dict):
        return False
    if selector.get("agent_ids") is not None:
        return name in (_texts(selector["agent_ids"]) or ())
    wanted = _texts(selector.get("tags"))
    if wanted is None or not tags:
        return False
    held = {tag.strip() for tag in tags if tag and tag.strip()}
    if selector.get("match_mode") == "any":
        return not held.isdisjoint(wanted)
    return held.issuperset(wanted)


def _watched_checks(connection: sa.Connection) -> list[_Check]:
    agents = connection.execute(
        sa.text(
            "SELECT id, agent_name, to_json(tags) AS tags FROM agents "
            "WHERE approval_status = 'active'"
        ).columns(id=sa.Uuid(), agent_name=sa.String(), tags=sa.JSON())
    ).all()
    active = {agent.id for agent in agents}
    checks = []
    for row in connection.execute(
        sa.text(
            "SELECT id, agent_id, check_type, display_name, to_json(tags) AS tags, "
            "assignment_mode, to_json(agent_selector) AS selector "
            "FROM checks WHERE enabled"
        ).columns(id=sa.Uuid(), agent_id=sa.Uuid(), tags=sa.JSON(), selector=sa.JSON())
    ):
        runners = (
            (row.agent_id,)
            if row.assignment_mode == "manual" and row.agent_id in active
            else tuple(
                agent.id
                for agent in agents
                if row.assignment_mode != "manual"
                and _selected(row.selector, agent.agent_name, agent.tags)
            )
        )
        if runners:
            checks.append(
                _Check(
                    row.id,
                    row.agent_id,
                    row.check_type,
                    row.display_name,
                    frozenset(row.tags or ()),
                    runners,
                )
            )
    return checks


def _filters(config: dict[str, Any]) -> dict[str, list[str]]:
    """The alert's check filters. Ones that cannot be read are none, as they are
    to the alert, which then covers every check."""
    stored = config.get("check_filters")
    if not isinstance(stored, dict) or not set(stored) <= _FILTERS:
        return {}
    given = {name: value for name, value in stored.items() if value is not None}
    if (
        not all(
            isinstance(value, list) and all(isinstance(item, str) for item in value)
            for value in given.values()
        )
        or not set(given.get("check_types", ())) <= _CHECK_TYPES
    ):
        return {}
    try:
        for agent_id in given.get("agent_ids", ()):
            UUID(agent_id)
    except ValueError:
        return {}
    return given


def _covered(filters: dict[str, list[str]], check: _Check) -> bool:
    agents = {UUID(agent_id) for agent_id in filters.get("agent_ids", ())}
    types, names = filters.get("check_types"), filters.get("check_names")
    return (
        (not agents or check.agent_id in agents)
        and (not types or check.check_type in types)
        and (
            not names
            or any(fnmatch.fnmatchcase(check.display_name, name) for name in names)
        )
        and set(filters.get("tags", ())) <= check.tags
    )


def _streak(config: dict[str, Any]) -> int:
    value = config.get("consecutive_failures", 1)
    return min(value, _MAX_STREAK) if isinstance(value, int) and value > 0 else 1


def _value(config: dict[str, Any]) -> float | None:
    value = config.get("value")
    if not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError, OverflowError:
        return None


def _probe(
    connection: sa.Connection, query: str, checks: Sequence[_Check], **values: int
) -> list[tuple[UUID, float, datetime]]:
    """`query`'s rows for each check at each agent that runs it."""
    runs = [(check.id, agent_id) for check in checks for agent_id in check.runners]
    rows = connection.execute(
        sa.text(query).columns(check_id=sa.Uuid()),
        {
            "check_ids": [check_id for check_id, _ in runs],
            "agent_ids": [agent_id for _, agent_id in runs],
            **values,
        },
    )
    return [(check_id, figure, at) for check_id, figure, at in rows]


def _hold() -> None:
    """Fill `alert_holds` from what is stored now."""
    connection = op.get_bind()
    alerts = [
        (alert_id, trigger_type, stored if isinstance(stored, dict) else {})
        for alert_id, trigger_type, stored in connection.execute(
            sa.text(
                "SELECT id, trigger_type, trigger_config FROM alerts "
                "WHERE is_global AND is_enabled AND deleted_at IS NULL"
            ).columns(id=sa.Uuid(), trigger_type=sa.String(), trigger_config=sa.JSON())
        )
    ]
    by_status = [
        _streak(config)
        for _, trigger, config in alerts
        if trigger in ("status_change", "repeated_failure")
    ]
    by_latency = any(trigger == "threshold" for _, trigger, _ in alerts)
    checks = _watched_checks(connection) if alerts else []
    failing = (
        _probe(connection, _FAILING, checks, longest=max(by_status))
        if by_status
        else []
    )
    latencies = _probe(connection, _LATENCIES, checks) if by_latency else []
    for alert_id, trigger, config in alerts:
        filters = _filters(config)
        covered = {check.id for check in checks if _covered(filters, check)}
        bad: list[tuple[UUID, float, datetime]] = []
        if trigger in ("status_change", "repeated_failure"):
            streak = _streak(config)
            bad = [row for row in failing if row[1] >= streak]
        elif trigger == "threshold":
            operator = config.get("operator", ">")
            compare = _COMPARE.get(operator) if isinstance(operator, str) else None
            value = _value(config)
            if compare is not None and value is not None:
                bad = [row for row in latencies if compare(float(row[1]), value)]
        since: dict[UUID, datetime | None] = {}
        if trigger in ("no_data", "agent_offline"):
            since = dict.fromkeys(covered)
        for check_id, _, at in bad:
            if check_id in covered:
                known = since.get(check_id)
                since[check_id] = max(known, at) if known else at
        if since:
            connection.execute(
                sa.text(_INSERT).bindparams(sa.bindparam("alert_id", type_=sa.Uuid())),
                {
                    "alert_id": alert_id,
                    "check_ids": list(since),
                    "since": list(since.values()),
                },
            )


def upgrade() -> None:
    op.create_table(
        "alert_holds",
        sa.Column("alert_id", sa.Uuid(), nullable=False, comment="The global alert"),
        sa.Column(
            "check_id",
            sa.Uuid(),
            nullable=False,
            comment="The check held back",
        ),
        sa.Column(
            "held_since",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="The held outage's newest result known; a silence alert's: when the "
            "alert came to cover the check",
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
        "WHERE a.is_global AND a.deleted_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM alert_holds h "
        "WHERE h.alert_id = a.id AND h.check_id = c.id) "
        "ON CONFLICT ON CONSTRAINT uq_alert_check DO NOTHING"
    )
    op.drop_table("alert_holds")
