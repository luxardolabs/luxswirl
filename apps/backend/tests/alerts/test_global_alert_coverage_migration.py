"""Migration 030 brings stored global alerts to every check without a burst.

A check an alert had no row for, down already at the upgrade, is not told of
until that outage ends; the next one is. The suite's schema is at head, so each
test runs the revision down first, stores its rows, then runs it up.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.check_placement import selects
from app.core.datetime_utils import utc_now
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.notification_log_model import NotificationLog
from app.schemas.alert_schema import AlertUpdate
from app.schemas.check_schema import CheckUpdate
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_provider,
)
from fixtures.outbox import decide_in
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parent.parent.parent
    / "alembic"
    / "versions"
    / "030_global_alert_coverage.py"
)


def _run(connection: Any, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev030", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, step)()


@pytest_asyncio.fixture(autouse=True)
async def _older_release(db: AsyncSession) -> None:
    await db.run_sync(lambda sync: _run(sync.connection(), "downgrade"))


async def _upgrade(db: AsyncSession) -> None:
    await _step(db, "upgrade")


async def _step(db: AsyncSession, step: str) -> None:
    await db.flush()
    await db.run_sync(lambda sync: _run(sync.connection(), step))
    # Read again as stored; the objects a test holds keep what they were loaded with.
    db.expunge_all()


async def _global(db: AsyncSession, trigger: str, **config: Any) -> Alert:
    enabled = config.pop("is_enabled", True)
    alert = make_alert(
        is_global=True, trigger_type=trigger, trigger_config=config, is_enabled=enabled
    )
    provider = make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
    )
    await db.flush()
    return alert


async def _check(
    db: AsyncSession, *results: dict[str, Any], ago: timedelta = timedelta()
) -> Check:
    """A check with these results, oldest first, a minute apart, all before now
    (before `ago`, when given)."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    start = utc_now() - ago - timedelta(minutes=len(results) + 1)
    for minute, fields in enumerate(results):
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                timestamp=start + timedelta(minutes=minute),
                **fields,
            )
        )
    await db.flush()
    return check


async def _held(db: AsyncSession, alert: Alert) -> set[Any]:
    rows = await db.execute(
        text("SELECT check_id FROM alert_holds WHERE alert_id = :a"),
        {"a": alert.id},
    )
    return set(rows.scalars())


async def _report(db: AsyncSession, check: Check, **fields: Any) -> None:
    result = make_check_result(check_id=check.id, agent_id=check.agent_id, **fields)
    db.add(result)
    await db.flush()
    await AlertDecisionCoreService.queue_report_results(
        db, [(check.id, result.timestamp)]
    )
    await decide_in(db)


async def _states(db: AsyncSession, alert: Alert, check: Check) -> list[str | None]:
    rows = await db.scalars(
        select(NotificationLog.notification_hash)
        .where(
            NotificationLog.alert_id == alert.id, NotificationLog.check_id == check.id
        )
        .order_by(NotificationLog.decision_seq)
    )
    return list(rows)


DOWN, UP = {"success": False}, {"success": True}
SLOW, FAST = {"latency_ms": 900.0}, {"latency_ms": 5.0}


@pytest.mark.parametrize(
    ("trigger", "config", "bad", "good", "told"),
    [
        ("status_change", {"consecutive_failures": 2}, DOWN, UP, "status:down"),
        (
            "repeated_failure",
            {"consecutive_failures": 2},
            DOWN,
            UP,
            "repeated_failure:down",
        ),
        (
            "threshold",
            {"operator": ">", "value": 100},
            SLOW,
            FAST,
            "threshold:breached",
        ),
    ],
)
async def test_an_outage_from_before_the_upgrade_is_not_told_of_the_next_one_is(
    db: AsyncSession,
    trigger: str,
    config: dict[str, Any],
    bad: dict[str, Any],
    good: dict[str, Any],
    told: str,
) -> None:
    alert = await _global(db, trigger, **config)
    down = await _check(db, good, bad, bad)
    fine = await _check(db, bad, bad, good)

    await _upgrade(db)

    assert await _held(db, alert) == {down.id}
    for _ in range(3):
        await _report(db, down, **bad)
    await _report(db, down, **good)
    # Neither the old outage nor its end: nobody was told of it.
    assert await _states(db, alert, down) == []
    assert await _held(db, alert) == set()

    for check in (down, fine):
        await _report(db, check, **bad)
        await _report(db, check, **bad)
        assert await _states(db, alert, check) == [told]


async def test_an_outage_not_yet_due_at_the_upgrade_is_told_of(
    db: AsyncSession,
) -> None:
    alert = await _global(db, "status_change", consecutive_failures=3)
    check = await _check(db, UP, DOWN, DOWN)

    await _upgrade(db)
    await _report(db, check, **DOWN)

    assert await _states(db, alert, check) == ["status:down"]


async def test_only_what_an_enabled_global_alert_did_not_cover_is_held(
    db: AsyncSession,
) -> None:
    down = await _check(db, DOWN)
    already = await _global(db, "status_change", consecutive_failures=1)
    db.add(make_alert_check_mapping(alert_id=already.id, check_id=down.id))
    disabled = await _global(db, "status_change", is_enabled=False)
    certificates = await _global(db, "ssl_cert_expiry", days_thresholds=[30])
    unreadable = await _global(db, "threshold", operator=">", value="soon")
    specific = make_alert()
    db.add(specific)

    await _upgrade(db)

    for alert in (already, disabled, certificates, unreadable, specific):
        assert await _held(db, alert) == set()


async def _silence_began(db: AsyncSession, check: Check, at: datetime) -> None:
    """Move the agent's last heartbeat and the check's birth to `at`."""
    await db.execute(
        text("UPDATE agents SET last_seen = :at WHERE id = :id"),
        {"at": at, "id": check.agent_id},
    )
    await db.execute(update(Check).where(Check.id == check.id).values(created_at=at))
    db.expunge_all()


@pytest.mark.parametrize("trigger", ["no_data", "agent_offline"])
async def test_a_silence_from_before_the_upgrade_is_not_told_of_a_later_one_is(
    db: AsyncSession, trigger: str
) -> None:
    await _global(db, trigger, missed_intervals=1)
    check = await _check(db)
    await _silence_began(db, check, utc_now() - timedelta(days=2))
    if trigger == "no_data":
        # Its agent is alive: the silence is the check's own.
        await db.execute(text("UPDATE agents SET last_seen = now()"))

    await _upgrade(db)
    assert (await SilenceAlertCoreService.evaluate(db)).notified == 0

    # The same silence, had it begun after the upgrade.
    await db.execute(
        text("UPDATE alert_holds SET held_since = now() - interval '3 days'")
    )
    db.expunge_all()
    assert (await SilenceAlertCoreService.evaluate(db)).notified == 1


# ── A check several agents run ──────────────────────────────────────────────


async def _replicated(db: AsyncSession, **states: list[dict[str, Any]]) -> Check:
    """A replicate check with these results by each agent, oldest first; it
    belongs to the last."""
    agents = {name: make_agent(tags=["region"]) for name in states}
    db.add_all(agents.values())
    await db.flush()
    check = make_check(
        agent_id=list(agents.values())[-1].id,
        assignment_mode="replicate",
        agent_selector={"tags": ["region"]},
    )
    db.add(check)
    await db.flush()
    at = utc_now() - timedelta(hours=1)
    for name, results in states.items():
        for fields in results:
            at += timedelta(minutes=1)
            db.add(
                make_check_result(
                    check_id=check.id,
                    agent_id=agents[name].id,
                    timestamp=at,
                    **fields,
                )
            )
    await db.flush()
    return check


@pytest.mark.parametrize(
    ("trigger", "config", "bad", "good"),
    [
        ("status_change", {"consecutive_failures": 2}, DOWN, UP),
        ("threshold", {"operator": ">", "value": 100}, SLOW, FAST),
    ],
)
async def test_a_check_one_agent_fails_is_held_though_another_passed_last(
    db: AsyncSession,
    trigger: str,
    config: dict[str, Any],
    bad: dict[str, Any],
    good: dict[str, Any],
) -> None:
    alert = await _global(db, trigger, **config)
    down = await _replicated(db, failing=[bad, bad], passing=[good, good])
    up = await _replicated(db, first=[bad, bad, good], second=[good])

    await _upgrade(db)

    assert await _held(db, alert) == {down.id}
    # The failing agent goes on failing: the same outage.
    failing = await _agent_that(db, down, **bad)
    await _report_from(db, down, failing, **bad)
    await _report_from(db, down, failing, **bad)
    assert await _states(db, alert, down) == []
    assert up.id not in await _held(db, alert)


async def test_failures_in_a_row_are_counted_for_each_agent(db: AsyncSession) -> None:
    alert = await _global(db, "status_change", consecutive_failures=3)
    await _replicated(db, one=[UP, DOWN, DOWN], two=[DOWN])

    await _upgrade(db)

    assert await _held(db, alert) == set()


async def test_each_alert_is_held_by_its_own_count(db: AsyncSession) -> None:
    check = await _check(db, UP, DOWN, DOWN)
    alerts = {
        n: await _global(db, "status_change", consecutive_failures=n) for n in (1, 2, 3)
    }

    await _upgrade(db)

    held = {n: await _held(db, alert) for n, alert in alerts.items()}
    assert held == {1: {check.id}, 2: {check.id}, 3: set()}


# ── The server that runs meanwhile, and going back ──────────────────────────


async def _mapped(db: AsyncSession, alert: Alert) -> dict[Any, bool]:
    rows = await db.execute(
        text(
            "SELECT check_id, is_enabled FROM alert_check_mappings WHERE alert_id = :a"
        ),
        {"a": alert.id},
    )
    return dict(rows.all())


async def test_a_held_pair_gets_no_mapping_row(db: AsyncSession) -> None:
    """The release before reads a mapping row as the alert covering the check, so
    a held pair with one would have it tell of every old outage at once."""
    alert = await _global(db, "status_change", consecutive_failures=1)
    silence = await _global(db, "no_data", missed_intervals=3)
    down = await _check(db, DOWN)

    await _upgrade(db)

    assert await _held(db, alert) == {down.id}
    assert await _held(db, silence) == {down.id}
    assert await _mapped(db, alert) == {}
    assert await _mapped(db, silence) == {}


async def _made_at(db: AsyncSession, row: Alert | Check, days_ago: int) -> None:
    await db.execute(
        update(type(row))
        .where(type(row).id == row.id)
        .values(created_at=utc_now() - timedelta(days=days_ago))
    )


async def test_the_downgrade_leaves_the_older_release_what_it_reads(
    db: AsyncSession,
) -> None:
    alert = await _global(db, "status_change", consecutive_failures=1)
    muted = await _global(db, "status_change", is_enabled=False)
    held, fine, before, off = [await _check(db, r) for r in (DOWN, UP, UP, UP)]
    for row, days in ((alert, 5), (muted, 5), (held, 3), (before, 9), (off, 3)):
        await _made_at(db, row, days)
    await _upgrade(db)
    await AlertCoreService.switch_off_for_checks(db, [alert.id], [off.id])

    await _step(db, "downgrade")

    assert await db.scalar(text("SELECT to_regclass('alert_holds')")) is None
    # The check made after the alert is watched, one switched off stays off. The
    # held pair and the check older than the alert are as before the upgrade. A
    # muted alert watches the checks made after it once it is enabled again.
    assert await _mapped(db, alert) == {fine.id: True, off.id: False}
    made_after = dict.fromkeys((held.id, fine.id, off.id), True)
    assert await _mapped(db, muted) == made_after

    await _upgrade(db)
    assert await _held(db, alert) == {held.id}
    assert await _mapped(db, alert) == {fine.id: True, off.id: False}


# ── A hold ends when the alert stops watching ───────────────────────────────


@pytest.mark.parametrize("how", ["alert", "check"])
async def test_switching_off_ends_the_hold(db: AsyncSession, how: str) -> None:
    """Nothing sees the held outage end while the alert is off, so a hold kept
    through that would hold back an outage that began meanwhile."""
    alert = await _global(db, "status_change", consecutive_failures=1)
    check, other = await _check(db, DOWN), await _check(db, DOWN)
    await _upgrade(db)
    assert await _held(db, alert) == {check.id, other.id}

    if how == "alert":
        await AlertCoreService.update_alert(db, alert.id, AlertUpdate(is_enabled=False))
        await AlertCoreService.update_alert(db, alert.id, AlertUpdate(is_enabled=True))
        assert await _held(db, alert) == set()
    else:
        await AlertCoreService.sync_check_alerts(db, check.id, [])
        await AlertCoreService.sync_check_alerts(db, check.id, [alert.id])
        assert await _held(db, alert) == {other.id}

    await _report(db, check, **DOWN)
    assert await _states(db, alert, check) == ["status:down"]


# ── A hold covers the one outage it was made for ────────────────────────────

PROD = {"tags": ["prod"]}
AT_UPGRADE = pytest.mark.parametrize("state", [UP, DOWN], ids=["up", "down"])


async def _change(db: AsyncSession, check: Check, **fields: Any) -> None:
    await CheckCoreService.update_check(
        db, check.id, CheckUpdate(**fields), actor_is_admin=True
    )
    await db.flush()


async def _status_alert(db: AsyncSession, **config: Any) -> Alert:
    return await _global(db, "status_change", consecutive_failures=1, **config)


@AT_UPGRADE
@pytest.mark.parametrize("how", ["check tagged in", "filters dropped"])
async def test_a_check_that_comes_under_the_filters_later_is_told_of(
    db: AsyncSession, state: dict[str, Any], how: str
) -> None:
    alert = await _status_alert(db, check_filters=PROD)
    check = await _check(db, UP, state)
    await _upgrade(db)
    await _report(db, check, **UP)
    await _report(db, check, **DOWN)

    if how == "check tagged in":
        await _change(db, check, tags=["prod"])
    else:
        await AlertCoreService.update_alert(
            db, alert.id, AlertUpdate(trigger_config={"consecutive_failures": 1})
        )
        await db.flush()

    await _report(db, check, **DOWN)
    await _report(db, check, **DOWN)
    assert await _states(db, alert, check) == ["status:down"]


@AT_UPGRADE
async def test_a_check_disabled_at_the_upgrade_is_told_of_once_enabled(
    db: AsyncSession, state: dict[str, Any]
) -> None:
    alert = await _status_alert(db)
    check = await _check(db, UP, state)
    check.enabled = False
    await _upgrade(db)
    await _change(db, check, enabled=True)

    await _report(db, check, **DOWN)
    await _report(db, check, **DOWN)
    assert await _states(db, alert, check) == ["status:down"]


@pytest.mark.parametrize("trigger", ["status_change", "threshold", "no_data"])
@pytest.mark.parametrize(
    "unwatched", ["disabled", "outside the filters", "agent paused", "no agent"]
)
async def test_only_a_check_the_alert_watches_at_the_upgrade_is_held(
    db: AsyncSession, trigger: str, unwatched: str
) -> None:
    config = {"check_filters": PROD, "operator": ">", "value": 100}
    alert = await _global(db, trigger, **config)
    bad = {"success": False, "latency_ms": 900.0}
    watched, other = await _check(db, bad), await _check(db, bad)
    watched.tags = other.tags = ["prod", "eu"]
    if unwatched == "disabled":
        other.enabled = False
    elif unwatched == "outside the filters":
        other.tags = ["eu"]
    elif unwatched == "agent paused":
        await db.flush()
        await db.execute(
            text("UPDATE agents SET approval_status = 'paused' WHERE id = :id"),
            {"id": other.agent_id},
        )
    else:
        other.assignment_mode = "replicate"
        other.agent_selector = {"tags": ["nowhere"]}

    await _upgrade(db)

    assert await _held(db, alert) == {watched.id}


@pytest.mark.parametrize(
    ("filters", "matched"),
    [
        ({"check_types": ["http"]}, True),
        ({"check_types": ["tcp"]}, False),
        ({"check_names": ["web-*"]}, True),
        ({"check_names": ["WEB-*"]}, False),
        ({"tags": ["prod", "eu"]}, True),
        ({"tags": ["prod", "us"]}, False),
        ({"agent_ids": ["agent"]}, True),
        ({"agent_ids": ["00000000-0000-4000-8000-000000000000"]}, False),
        ({"tags": []}, True),
        # Filters that cannot be read are none.
        ({"tags": "us"}, True),
        ({"unknown": ["x"]}, True),
        ("prod", True),
        ({"check_types": ["no such type"]}, True),
    ],
)
async def test_the_upgrade_reads_the_filters_as_the_alert_does(
    db: AsyncSession, filters: Any, matched: bool
) -> None:
    check = await _check(db, DOWN)
    check.check_type, check.display_name = "http", "web-1"
    check.tags = ["prod", "eu"]
    if isinstance(filters, dict) and filters.get("agent_ids") == ["agent"]:
        filters = {"agent_ids": [str(check.agent_id)]}
    alert = await _status_alert(db, check_filters=filters)

    await _upgrade(db)

    assert await _held(db, alert) == ({check.id} if matched else set())
    # The rule itself, on the same alert and check.
    stored = await db.get(Alert, alert.id)
    assert stored is not None
    assert (await AlertCoverageCoreService.covers(db, stored, check.id)) is matched


@pytest.mark.parametrize(
    "config",
    [{"value": 100}, {"value": "NaN"}, {"value": True}, ["a list"], {"value": 10**400}],
    ids=["number", "nan", "bool", "list", "too large for a float"],
)
async def test_a_dirty_threshold_neither_stops_the_upgrade_nor_a_decision(
    db: AsyncSession, config: Any, caplog: pytest.LogCaptureFixture
) -> None:
    alert = await _global(db, "threshold")
    check = await _check(db, DOWN)
    await db.execute(
        update(Alert).where(Alert.id == alert.id).values(trigger_config=config)
    )
    await _upgrade(db)
    if isinstance(config, dict):
        await _report(db, check, **SLOW)
        assert "Alert evaluation failed" not in caplog.text


async def test_a_latency_equal_to_the_threshold_is_held(db: AsyncSession) -> None:
    alert = await _global(db, "threshold", operator="==", value=900)
    check = await _check(db, SLOW)
    await _upgrade(db)
    assert await _held(db, alert) == {check.id}


async def _store_only(db: AsyncSession, check: Check, **fields: Any) -> None:
    """A result stored and evaluated by no alert."""
    db.add(make_check_result(check_id=check.id, agent_id=check.agent_id, **fields))
    await db.flush()


@pytest.mark.parametrize(
    ("trigger", "bad", "good", "told"),
    [
        ("status_change", DOWN, UP, "status:down"),
        ("threshold", SLOW, FAST, "threshold:breached"),
    ],
)
async def test_a_good_result_no_alert_evaluated_ends_the_hold(
    db: AsyncSession,
    trigger: str,
    bad: dict[str, Any],
    good: dict[str, Any],
    told: str,
) -> None:
    alert = await _global(db, trigger, operator=">", value=100)
    check = await _check(db, bad)
    await _upgrade(db)
    await _report(db, check, **bad)
    assert await _states(db, alert, check) == []

    await _store_only(db, check, **good)
    await _report(db, check, **bad)
    assert await _states(db, alert, check) == [told]


async def test_an_outage_after_a_long_silence_is_told_of(db: AsyncSession) -> None:
    """Its agent was away for a month: whether the check came back up meanwhile
    is not known."""
    alert = await _status_alert(db)
    check = await _check(db, DOWN, ago=timedelta(days=30))
    await _upgrade(db)
    await _report(db, check, **DOWN)
    assert await _states(db, alert, check) == ["status:down"]


async def _report_from(
    db: AsyncSession, check: Check, agent_id: Any, **fields: Any
) -> None:
    result = make_check_result(check_id=check.id, agent_id=agent_id, **fields)
    db.add(result)
    await db.flush()
    await AlertDecisionCoreService.queue_report_results(
        db, [(check.id, result.timestamp)]
    )
    await decide_in(db)


async def _agent_that(db: AsyncSession, check: Check, **reported: Any) -> Any:
    """The agent with such a result of the check."""
    return await db.scalar(
        select(CheckResult.agent_id).filter_by(check_id=check.id, **reported).limit(1)
    )


async def test_another_agent_that_starts_to_fail_is_told_of(db: AsyncSession) -> None:
    alert = await _status_alert(db)
    check = await _replicated(db, failing=[DOWN, DOWN], passing=[UP, UP])
    failing = await _agent_that(db, check, **DOWN)
    passing = await _agent_that(db, check, **UP)
    await _upgrade(db)

    # The held agent goes on failing beside one that passes: the same outage.
    for _ in range(2):
        await _report_from(db, check, passing, **UP)
        await _report_from(db, check, failing, **DOWN)
    assert await _states(db, alert, check) == []

    await _report_from(db, check, passing, **DOWN)
    assert await _states(db, alert, check) == ["status:down"]


async def test_a_check_moved_to_another_agent_is_told_of(db: AsyncSession) -> None:
    alert = await _status_alert(db)
    check = await _check(db, DOWN)
    agent = make_agent()
    db.add(agent)
    await _upgrade(db)
    await _change(db, check, agent_id=agent.id)
    await _report_from(db, check, agent.id, **DOWN)
    assert await _states(db, alert, check) == ["status:down"]


@pytest.mark.parametrize("how", ["disabled", "filtered out", "agent paused"])
async def test_a_pair_the_alert_stops_watching_loses_its_hold(
    db: AsyncSession, how: str
) -> None:
    """Nothing sees the held outage end meanwhile."""
    alert = await _status_alert(db)
    check, kept = await _check(db, DOWN), await _check(db, DOWN)
    kept.tags = ["prod"]
    await _upgrade(db)
    await SilenceAlertCoreService.evaluate(db)
    assert await _held(db, alert) == {check.id, kept.id}

    if how == "disabled":
        await _change(db, check, enabled=False)
    elif how == "filtered out":
        await AlertCoreService.update_alert(
            db, alert.id, AlertUpdate(trigger_config={"check_filters": PROD})
        )
    else:
        await db.execute(
            text("UPDATE agents SET approval_status = 'paused' WHERE id = :id"),
            {"id": check.agent_id},
        )
    await db.flush()
    db.expire_all()
    await SilenceAlertCoreService.evaluate(db)
    assert await _held(db, alert) == {kept.id}


async def test_a_check_reporting_at_the_upgrade_is_told_of_when_it_goes_silent(
    db: AsyncSession,
) -> None:
    """Made long before the upgrade, reporting through it, silent since."""
    alert = await _global(db, "no_data", missed_intervals=1)
    check = await _check(db, UP, ago=timedelta(days=2))
    await db.execute(text("UPDATE agents SET last_seen = now()"))
    await db.execute(
        update(Check)
        .where(Check.id == check.id)
        .values(created_at=utc_now() - timedelta(days=30))
    )
    await _upgrade(db)
    await db.execute(
        text("UPDATE alert_holds SET held_since = now() - interval '3 days'")
    )
    db.expunge_all()
    assert (await SilenceAlertCoreService.evaluate(db)).notified == 1
    assert await _states(db, alert, check) == ["no_data:silent"]


@pytest.mark.parametrize(
    "selector",
    [
        {"tags": ["region"]},
        {"tags": ["region", "other"], "match_mode": "any"},
        {"tags": ["other"]},
        {"agent_ids": ["agent-030"]},
        {"agent_ids": None, "tags": ["region"]},
        {"agent_ids": [], "tags": ["region"]},
        {"tags": "region"},
        {"tags": 5},
        {"tags": [{"a": 1}]},
        {"tags": [["region"]]},
        {"tags": ["region", 5], "match_mode": "any"},
        {"agent_ids": 5},
        {"agent_ids": True},
        {"agent_ids": "xx-agent-030-xx"},
        {"agent_ids": {"agent-030": 1}},
        {},
        ["region"],
        "region",
        None,
    ],
    ids=str,
)
async def test_a_stored_selector_is_read_as_the_server_reads_it(
    db: AsyncSession, selector: Any
) -> None:
    alert = await _global(db, "no_data")
    agent = make_agent(agent_name="agent-030", tags=["region"])
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, assignment_mode="replicate", agent_selector=selector
    )
    db.add(check)

    await _upgrade(db)

    watched = selects(selector, "agent-030", ["region"])
    assert await _held(db, alert) == ({check.id} if watched else set())


@pytest.mark.parametrize("operator", [[">"], {"is": ">"}, 5, None])
async def test_an_operator_no_rule_reads_holds_nothing(
    db: AsyncSession, operator: Any
) -> None:
    alert = await _global(db, "threshold", operator=operator, value=100)
    await _check(db, SLOW)

    await _upgrade(db)

    assert await _held(db, alert) == set()


async def test_a_streak_stored_as_a_boolean_is_one_failure(db: AsyncSession) -> None:
    alert = await _global(db, "status_change", consecutive_failures=True)
    down = await _check(db, UP, DOWN)

    await _upgrade(db)

    assert await _held(db, alert) == {down.id}
