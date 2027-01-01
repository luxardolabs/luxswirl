"""The time the server was down is nobody's silence: neither an agent nor a check is told
of as silent before the server has been up for that silence's whole threshold."""

from __future__ import annotations

from datetime import timedelta

import pytest
from app.core import server_start
from app.core.alert_state import AGENT_OFFLINE, CHECK_SILENT
from app.core.datetime_utils import utc_now
from app.core.liveness import heartbeat_interval, silent_after
from app.models.alert_model import Alert
from app.models.notification_log_model import NotificationLog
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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

CHECK_THRESHOLD = silent_after(60)


def _up_for(monkeypatch: pytest.MonkeyPatch, up: timedelta) -> None:
    monkeypatch.setattr(server_start, "STARTED_AT", utc_now() - up)


async def _seed(
    db: AsyncSession, trigger_type: str, *, agent_ago: timedelta, result_ago: timedelta
) -> tuple[Alert, timedelta]:
    """An alert over one check, and how long its agent may be silent."""
    now = utc_now()
    agent = make_agent(last_seen=now - agent_ago)
    alert = make_alert(
        trigger_type=trigger_type, trigger_config={"missed_intervals": 3}
    )
    provider = make_notification_provider()
    db.add_all([agent, alert, provider])
    await db.flush()
    check = make_check(agent_id=agent.id, interval_seconds=60)
    check.created_at = now - timedelta(days=1)
    db.add(check)
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=alert.id, check_id=check.id),
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
            make_check_result(
                check_id=check.id, agent_id=agent.id, timestamp=now - result_ago
            ),
        ]
    )
    await db.flush()
    return alert, silent_after(heartbeat_interval(agent))


async def _told(db: AsyncSession, alert: Alert) -> list[str | None]:
    await SilenceAlertCoreService.evaluate(db)
    rows = await db.execute(
        select(NotificationLog.notification_hash).where(
            NotificationLog.alert_id == alert.id
        )
    )
    return list(rows.scalars())


async def test_an_agent_is_not_offline_for_the_time_the_server_was_down(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    alert, _ = await _seed(
        db,
        "agent_offline",
        agent_ago=timedelta(minutes=10),
        result_ago=timedelta(minutes=10),
    )
    _up_for(monkeypatch, timedelta(seconds=5))

    assert await _told(db, alert) == []


async def test_an_agent_still_silent_its_threshold_after_the_start_is_offline(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    alert, threshold = await _seed(
        db,
        "agent_offline",
        agent_ago=timedelta(minutes=10),
        result_ago=timedelta(minutes=10),
    )
    _up_for(monkeypatch, threshold - timedelta(seconds=5))
    assert await _told(db, alert) == []

    _up_for(monkeypatch, threshold + timedelta(seconds=5))
    assert await _told(db, alert) == [AGENT_OFFLINE]


async def test_a_check_is_not_silent_for_the_time_the_server_was_down(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    alert, _ = await _seed(
        db, "no_data", agent_ago=timedelta(0), result_ago=timedelta(minutes=10)
    )
    _up_for(monkeypatch, CHECK_THRESHOLD - timedelta(seconds=5))
    assert await _told(db, alert) == []

    _up_for(monkeypatch, CHECK_THRESHOLD + timedelta(seconds=5))
    assert await _told(db, alert) == [CHECK_SILENT]


async def test_an_outage_told_before_the_start_is_neither_ended_nor_told_twice(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    alert, threshold = await _seed(
        db,
        "agent_offline",
        agent_ago=timedelta(minutes=10),
        result_ago=timedelta(minutes=10),
    )
    assert await _told(db, alert) == [AGENT_OFFLINE]

    for up in (timedelta(seconds=5), threshold + timedelta(seconds=5)):
        _up_for(monkeypatch, up)
        assert await _told(db, alert) == [AGENT_OFFLINE]
