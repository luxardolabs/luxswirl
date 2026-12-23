"""Migration 030 brings stored global alerts to every check without a burst.

A check an alert had no row for, down already at the upgrade, is not told of
until that outage ends; the next one is. The suite's schema is at head, so the
revision is run down and up again over rows stored before it.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.notification_log_model import NotificationLog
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


def _run(connection: Any) -> None:
    spec = importlib.util.spec_from_file_location("rev030", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        module.downgrade()
        module.upgrade()


async def _upgrade(db: AsyncSession) -> None:
    await db.flush()
    await db.run_sync(lambda sync: _run(sync.connection()))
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
        text(
            "SELECT check_id FROM alert_check_mappings "
            "WHERE alert_id = :a AND held_since IS NOT NULL"
        ),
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
        text("UPDATE alert_check_mappings SET held_since = now() - interval '3 days'")
    )
    db.expunge_all()
    assert (await SilenceAlertCoreService.evaluate(db)).notified == 1
