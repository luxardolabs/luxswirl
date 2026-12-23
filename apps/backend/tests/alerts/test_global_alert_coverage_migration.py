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
from app.core.datetime_utils import utc_now
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.notification_log_model import NotificationLog
from app.schemas.alert_schema import AlertUpdate
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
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


async def _check(db: AsyncSession, *results: dict[str, Any]) -> Check:
    """A check with these results, oldest first, a minute apart, all before now."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    start = utc_now() - timedelta(minutes=len(results) + 1)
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
    await _report(db, down, **bad)
    await _report(db, down, **bad)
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
    return {check_id: is_enabled for check_id, is_enabled in rows}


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
    disabled = await _global(db, "status_change", is_enabled=False)
    held, fine, before, off = [await _check(db, r) for r in (DOWN, UP, UP, UP)]
    for row, days in ((alert, 5), (disabled, 5), (held, 3), (before, 9), (off, 3)):
        await _made_at(db, row, days)
    await _upgrade(db)
    await AlertCoreService.switch_off_for_checks(db, [alert.id], [off.id])

    await _step(db, "downgrade")

    assert await db.scalar(text("SELECT to_regclass('alert_holds')")) is None
    # The check made after the alert is watched, one switched off stays off. The
    # held pair and the check older than the alert are as before the upgrade.
    assert await _mapped(db, alert) == {fine.id: True, off.id: False}
    assert await _mapped(db, disabled) == {}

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
