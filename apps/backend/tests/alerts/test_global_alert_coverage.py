"""An enabled global alert covers every check its filters match, whenever and
however either was made.

The checks here are inserted straight into the table, with nothing told to the
alerts, as any path that makes a check might: coverage is read when a result is
queued and decided, so no path can leave a check unwatched.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException, ValidationException
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.webhook import WebhookNotificationProvider
from app.schemas.alert_schema import AlertCreate, AlertUpdate
from app.services.core.admin_alert_core_service import AdminAlertCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from app.services.views.alerts_view_service import AlertsViewService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_provider,
)
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _check(db: AsyncSession, **fields: Any) -> Check:
    if "agent_id" not in fields:
        agent = make_agent()
        db.add(agent)
        await db.flush()
        fields["agent_id"] = agent.id
    check = make_check(**fields)
    db.add(check)
    await db.flush()
    return check


async def _global(
    db: AsyncSession, filters: dict[str, Any] | None = None, **fields: Any
) -> Alert:
    """A global alert with a provider and no mapping to any check."""
    config = fields.pop("trigger_config", {"consecutive_failures": 1})
    if filters is not None:
        config = {**config, "check_filters": filters}
    alert = make_alert(is_global=True, trigger_config=config, **fields)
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


async def _report(db: AsyncSession, check: Check, *, success: bool = False) -> int:
    """The check's next result, stored and queued as a report does; how many
    results were queued."""
    result = make_check_result(
        check_id=check.id, agent_id=check.agent_id, success=success
    )
    db.add(result)
    await db.flush()
    return await AlertDecisionCoreService.queue_report_results(
        db, [(check.id, result.timestamp)]
    )


async def _states(db: AsyncSession, alert: Alert, check: Check) -> list[str | None]:
    """What the alert recorded for the check, oldest first."""
    await decide_in(db)
    rows = await db.scalars(
        select(NotificationLog.notification_hash)
        .where(
            NotificationLog.alert_id == alert.id, NotificationLog.check_id == check.id
        )
        .order_by(NotificationLog.decision_seq)
    )
    return list(rows)


# ── Whenever either was made ────────────────────────────────────────────────


@pytest.mark.parametrize("first", ["check", "alert"])
async def test_a_check_is_covered_whichever_was_made_first(
    db: AsyncSession, first: str
) -> None:
    if first == "check":
        check = await _check(db)
        alert = await _global(db)
    else:
        alert = await _global(db)
        check = await _check(db)

    assert await _report(db, check) == 1

    assert await _states(db, alert, check) == ["status:down"]


async def test_enabling_a_global_alert_covers_the_checks_made_while_it_was_off(
    db: AsyncSession,
) -> None:
    alert = await _global(db, is_enabled=False)
    check = await _check(db)
    assert await _report(db, check) == 0

    await AlertCoreService.update_alert(db, alert.id, AlertUpdate(is_enabled=True))
    await _report(db, check)
    assert await _states(db, alert, check) == ["status:down"]

    # Off and on again once it was told of: still covered, and started afresh, so
    # it tells of the outage it finds, then of its end.
    await db.execute(update(NotificationLog).values(status="sent"))
    await AlertCoreService.update_alert(db, alert.id, AlertUpdate(is_enabled=False))
    await AlertCoreService.update_alert(db, alert.id, AlertUpdate(is_enabled=True))
    await _report(db, check)
    await _report(db, check, success=True)
    states = await _states(db, alert, check)
    assert states == [
        "status:down",
        "before:check:down",
        "status:down",
        "status:up",
    ]


async def test_a_check_already_down_is_told_of_at_its_next_result_once(
    db: AsyncSession,
) -> None:
    check = await _check(db)
    assert await _report(db, check) == 0
    alert = await _global(db)
    assert await _states(db, alert, check) == []

    await _report(db, check)
    await _report(db, check)

    assert await _states(db, alert, check) == ["status:down"]


@pytest.mark.parametrize(
    ("fields", "result"),
    [
        (
            {"trigger_type": "threshold", "trigger_config": {"value": 100}},
            {"latency_ms": 500.0},
        ),
        (
            {
                "trigger_type": "ssl_cert_expiry",
                "trigger_config": {"days_thresholds": [30]},
            },
            {
                "metrics": json.dumps(
                    {"response": {"ssl_certificate": {"days_until_expiration": 5}}}
                )
            },
        ),
    ],
    ids=["threshold", "ssl"],
)
async def test_every_result_trigger_covers_an_existing_check(
    db: AsyncSession, fields: dict[str, Any], result: dict[str, Any]
) -> None:
    check = await _check(db)
    alert = await _global(db, **fields)
    row = make_check_result(check_id=check.id, agent_id=check.agent_id, **result)
    db.add(row)
    await db.flush()

    await AlertDecisionCoreService.queue_report_results(db, [(check.id, row.timestamp)])

    assert len(await _states(db, alert, check)) == 1


# ── Narrowed by its filters, read as the check is now ───────────────────────


@pytest.mark.parametrize(
    ("filters", "covered"),
    [
        ({"tags": ["prod"]}, True),
        ({"tags": ["prod", "web"]}, True),
        ({"tags": ["prod", "db"]}, False),
        ({"check_types": ["http", "ping"]}, True),
        ({"check_types": ["http"]}, False),
        ({"check_names": ["api-*"]}, True),
        ({"check_names": ["web-*", "api-0?"]}, True),
        ({"check_names": ["API-*"]}, False),
        ({"agent_ids": ["OWN"]}, True),
        ({"agent_ids": ["OTHER"]}, False),
        ({"tags": ["prod"], "check_types": ["http"]}, False),
        ({"tags": [], "agent_ids": []}, True),
    ],
    ids=str,
)
async def test_a_check_is_covered_when_it_matches_every_filter(
    db: AsyncSession, filters: dict[str, Any], covered: bool
) -> None:
    check = await _check(
        db, tags=["prod", "web"], check_type="ping", display_name="api-01"
    )
    if "agent_ids" in filters:
        ids = {"OWN": str(check.agent_id), "OTHER": str(uuid4())}
        filters = {**filters, "agent_ids": [ids[a] for a in filters["agent_ids"]]}
    alert = await _global(db, filters)

    assert await _report(db, check) == int(covered)
    assert await _states(db, alert, check) == (["status:down"] if covered else [])
    assert (await AdminAlertCoreService.get_alert(db, alert.id)).check_ids == (
        [check.id] if covered else []
    )


async def test_an_untagged_check_does_not_match_a_tag(db: AsyncSession) -> None:
    check = await _check(db, tags=None)
    await _global(db, {"tags": ["prod"]})
    assert await _report(db, check) == 0


async def test_coverage_follows_the_check_s_tags(db: AsyncSession) -> None:
    check = await _check(db, tags=[])
    alert = await _global(db, {"tags": ["prod"]})
    await _report(db, check)
    assert await _states(db, alert, check) == []

    check.tags = ["prod"]
    await _report(db, check)
    assert await _states(db, alert, check) == ["status:down"]

    check.tags = []
    assert await _report(db, check, success=True) == 0


async def test_a_non_global_alert_reads_no_filter(db: AsyncSession) -> None:
    check = await _check(db, tags=[])
    alert = await _global(db, {"tags": ["prod"]})
    alert.is_global = False
    await db.flush()
    assert await _report(db, check) == 0

    await AlertCoreService.add_check(db, alert.id, check.id)
    await _report(db, check)
    assert await _states(db, alert, check) == ["status:down"]


async def test_saving_the_web_form_keeps_the_filters_it_does_not_show(
    db: AsyncSession,
) -> None:
    alert = await _global(db, {"tags": ["prod"]})

    await AlertsViewService.update_alert(
        db,
        alert.id,
        name=alert.name,
        description=None,
        is_enabled=True,
        notify_on_recovery=True,
        resend_interval_minutes=None,
        max_resends=None,
        custom_subject=None,
        custom_message=None,
        trigger_config={"on_status": ["error"], "consecutive_failures": 4},
    )

    stored = (await AlertCoreService.get_alert_by_id(db, alert.id)).trigger_config
    assert stored["consecutive_failures"] == 4
    assert stored["check_filters"] == {"tags": ["prod"]}


# ── One pair's own state still holds ────────────────────────────────────────


async def test_a_global_alert_switched_off_for_a_check_stays_off(
    db: AsyncSession,
) -> None:
    check, other = await _check(db), await _check(db)
    alert = await _global(db)
    own = make_alert()
    db.add(own)
    await db.flush()
    assert await AlertCoreService.get_alert_ids_for_check(db, check.id) == {alert.id}

    # The check form, saved with the global alert unticked.
    await AlertCoreService.sync_check_alerts(db, check.id, [own.id])
    assert await AlertCoreService.get_alert_ids_for_check(db, check.id) == {own.id}
    await _report(db, check)
    await _report(db, other)
    assert await _states(db, alert, check) == []
    assert await _states(db, alert, other) == ["status:down"]
    detail = await AdminAlertCoreService.get_alert(db, alert.id)
    assert (detail.check_ids, detail.check_count) == ([other.id], 1)

    # Ticked again.
    await AlertCoreService.sync_check_alerts(db, check.id, [own.id, alert.id])
    await _report(db, check)
    assert await _states(db, alert, check) == ["status:down"]


async def test_assigning_another_alert_in_bulk_switches_no_global_one_off(
    db: AsyncSession,
) -> None:
    check = await _check(db)
    alert = await _global(db)
    own = make_alert()
    db.add(own)
    await db.flush()

    await AlertCoreService.bulk_assign_to_checks(db, own.id, [check.id])

    ticked = await AlertCoreService.get_alert_ids_for_check(db, check.id)
    assert ticked == {alert.id, own.id}

    await AlertCoreService.bulk_clear_from_checks(db, [check.id])
    assert await AlertCoreService.get_alert_ids_for_check(db, check.id) == set()
    await AlertCoreService.bulk_assign_to_checks(db, alert.id, [check.id])
    assert await AlertCoreService.get_alert_ids_for_check(db, check.id) == {alert.id}


async def test_a_snooze_holds_a_pair_that_has_no_row(db: AsyncSession) -> None:
    check = await _check(db)
    alert = await _global(db)

    await AlertCoreService.snooze_alert_check(db, alert.id, check.id, 15)
    await _report(db, check)
    assert await _states(db, alert, check) == []

    await AlertCoreService.unsnooze_alert_check(db, alert.id, check.id)
    await _report(db, check)
    assert await _states(db, alert, check) == ["status:down"]


async def test_a_check_the_alert_does_not_cover_cannot_be_snoozed(
    db: AsyncSession,
) -> None:
    check = await _check(db, tags=[])
    alert = await _global(db, {"tags": ["prod"]})
    with pytest.raises(NotFoundException):
        await AlertCoreService.snooze_alert_check(db, alert.id, check.id, 15)


@pytest.mark.parametrize("switched_off", [False, True])
async def test_a_delivery_asks_whether_the_alert_still_covers_the_check(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, switched_off: bool
) -> None:
    sent: list[str] = []

    async def send(self: Any, context: Any) -> bool:
        sent.append(context.check_name)
        return True

    monkeypatch.setattr(WebhookNotificationProvider, "send", send)
    check = await _check(db)
    alert = await _global(db)
    await _report(db, check)
    await decide_in(db)
    if switched_off:
        await AlertCoreService.sync_check_alerts(db, check.id, [])

    await deliver_in(db)

    assert sent == ([] if switched_off else [check.display_name])
    status, why = (
        await db.execute(
            select(NotificationLog.status, NotificationLog.error_message).where(
                NotificationLog.alert_id == alert.id
            )
        )
    ).one()
    expected = ("suppressed", "Check is not on the alert")
    assert (status, why) == (expected if switched_off else ("sent", None))


# ── The silence alerts ──────────────────────────────────────────────────────


async def _silent_check(db: AsyncSession, *, agent_seen_ago: timedelta) -> Check:
    agent = make_agent(last_seen=utc_now() - agent_seen_ago)
    db.add(agent)
    await db.flush()
    return await _check(
        db,
        agent_id=agent.id,
        interval_seconds=60,
        created_at=utc_now() - timedelta(days=1),
        tags=["prod"],
    )


@pytest.mark.parametrize(
    ("filters", "off", "notified"),
    [
        (None, False, 1),
        ({"tags": ["prod"]}, False, 1),
        ({"tags": ["db"]}, False, 0),
        (None, True, 0),
    ],
    ids=["all", "matching", "filtered-out", "switched-off"],
)
@pytest.mark.parametrize(
    ("trigger", "seen_ago"),
    [("no_data", timedelta(0)), ("agent_offline", timedelta(hours=1))],
)
async def test_a_silence_alert_covers_as_the_others_do(
    db: AsyncSession,
    trigger: str,
    seen_ago: timedelta,
    filters: dict[str, Any] | None,
    off: bool,
    notified: int,
) -> None:
    check = await _silent_check(db, agent_seen_ago=seen_ago)
    await _global(
        db,
        filters,
        trigger_type=trigger,
        trigger_config={"missed_intervals": 3},
    )
    if off:
        await AlertCoreService.sync_check_alerts(db, check.id, [])

    first = await SilenceAlertCoreService.evaluate(db)
    again = await SilenceAlertCoreService.evaluate(db)

    assert (first.notified, again.notified) == (notified, 0)


# ── What it costs, and what it refuses ──────────────────────────────────────


@contextmanager
def _statements(db: AsyncSession) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(
        conn: Any, cursor: Any, sql: str, params: Any, context: Any, many: Any
    ) -> None:
        seen.append(sql)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def test_queueing_a_report_costs_the_same_however_many_checks(
    db: AsyncSession,
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    checks = [make_check(agent_id=agent.id, tags=["prod"]) for _ in range(300)]
    db.add_all(checks)
    await db.flush()
    await _global(db)
    await _global(db, {"tags": ["prod"]})
    now = utc_now()

    counts: list[int] = []
    for size in (1, 300):
        keys: list[tuple[UUID, Any]] = [(c.id, now) for c in checks[:size]]
        with _statements(db) as seen:
            queued = await AlertDecisionCoreService.queue_report_results(db, keys)
        assert queued == size
        counts.append(len(seen))

    # Own alerts, global alerts, switched-off pairs, filter facts, the insert.
    assert counts == [5, 5]


async def test_a_global_alert_named_with_checks_is_refused(db: AsyncSession) -> None:
    check = await _check(db)
    with pytest.raises(ValidationException, match="takes no check_ids"):
        await AlertCoreService.create_alert(
            db,
            AlertCreate(
                name="both",
                trigger_type="status_change",
                trigger_config={},
                is_global=True,
                check_ids=[check.id],
            ),
        )
    assert await db.scalar(select(func.count(Alert.id))) == 0
