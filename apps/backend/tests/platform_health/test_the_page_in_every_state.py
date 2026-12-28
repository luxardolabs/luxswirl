"""The Alerting page and its forms, drawn in each state an install can be in."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.enum_model import NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.models.outside_watch_model import OutsideWatch
from app.schemas.alerting_health_schema import StarterAlertsCreate
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.maintenance import open_window
from fixtures.platform import make_platform, minutes_ago, platform_alert
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _page(db: AsyncSession, path: str = "/alerting", role: str = "admin") -> str:
    async with web_client_as(db, role) as web:
        answer = await web.get(path)
    assert answer.status_code == 200, answer.text[:300]
    return answer.text


async def test_an_install_with_nothing_wrong(db: AsyncSession) -> None:
    agent = make_agent(last_seen=utc_now())
    provider = make_notification_provider(last_test_at=minutes_ago(1))
    db.add_all([agent, provider])
    await db.flush()
    db.add(make_check(agent_id=agent.id))
    await AlertingHealthCoreService.add_starters(
        db, StarterAlertsCreate(notification_provider_ids=[provider.id])
    )
    page = await _page(db)
    assert "In order" in page
    assert "need a look" not in page
    assert "None is missing" in await _page(db, "/alerting/starter-alerts")


async def test_an_install_with_no_provider(db: AsyncSession) -> None:
    assert "Add one</a>" in await _page(db)
    # Where providers are added is an admin's page.
    editors = await _page(db, role="editor")
    assert "nobody is told of anything" in editors
    assert "Add one</a>" not in editors
    form = await _page(db, "/alerting/platform-alerts/new")
    assert "There is no notification provider yet" in form


async def test_a_provider_that_is_off_is_said_to_be_on_the_forms(
    db: AsyncSession,
) -> None:
    db.add(make_notification_provider(friendly_name="old hook", is_enabled=False))
    alert = make_alert()
    db.add(alert)
    await db.flush()
    for form in ("/alerting/platform-alerts/new", f"/alerts/{alert.id}/edit-form"):
        assert "(off)" in await _page(db, form), form


async def test_a_problem_held_and_one_snoozed(db: AsyncSession) -> None:
    platform = await make_platform(
        db, container_process_limit=1000, dead_letters_grew_at=utc_now()
    )
    await platform_alert(db, "mail.example.test")
    await open_window(db, agents=[platform.agent.id])
    for _ in range(2):
        await platform.watch(6, container_processes=950)
    first = next(p for p in await platform.problems() if p.kind == "agent_near_limit")
    first.snoozed_until = utc_now() + timedelta(hours=2)
    await db.flush()
    page = await _page(db)
    assert "snoozed until" in page
    assert "Unsnooze" in page
    assert "Snooze a day" in page
    assert "maintenance: patch night" in page


async def test_a_providers_last_word_and_what_was_sent(db: AsyncSession) -> None:
    agent = make_agent(last_seen=utc_now())
    db.add(agent)
    await db.flush()
    alert, (works, failed) = await platform_alert(
        db, "works.example.test", "failed.example.test"
    )
    failed.last_test_at, failed.last_test_error = minutes_ago(3), "HTTP 401"
    works.last_test_at = minutes_ago(5)
    checks = [
        make_check(agent_id=agent.id, display_name=name) for name in ("shop", "mail")
    ]
    db.add_all(checks)
    await db.flush()
    db.add_all(
        NotificationLog(
            alert_id=alert.id,
            notification_provider_id=works.id,
            check_id=check.id,
            status=NotificationStatus.SENT,
            reached=True,
            sent_at=minutes_ago(9),
            delivered_at=minutes_ago(9),
        )
        for check in checks
    )
    await db.flush()
    page = await _page(db)
    assert "Last received" in page
    assert ": HTTP 401" in page
    assert "mail (1), shop (1)" in page


async def test_what_is_held_back_and_switched_off(db: AsyncSession) -> None:
    agent = make_agent(last_seen=utc_now())
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="shop")
    on, off = make_alert(name="outages"), make_alert(name="old one", is_enabled=False)
    db.add_all([check, on, off])
    await db.flush()
    db.add(
        make_alert_check_mapping(
            alert_id=on.id,
            check_id=check.id,
            snoozed_until=utc_now() + timedelta(hours=1),
        )
    )
    await open_window(db, checks=[check.id])
    page = await _page(db)
    assert "Switched off: old one" in page
    assert "Maintenance: patch night, 1 check, until" in page
    assert "outages snoozed for shop until" in page


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ({"is_enabled": False}, "is not called: it is switched off"),
        ({"held_back": "alerts are not being decided"}, "Not called: alerts are not"),
        ({"last_error": "HTTP 404"}, "failed: HTTP 404"),
        ({"last_answered_at": utc_now()}, "last took a call"),
        ({}, "is called within a minute"),
    ],
)
async def test_the_outside_watch_in_each_state(
    db: AsyncSession, state: dict[str, Any], said: str
) -> None:
    db.add(
        OutsideWatch(url="https://hc.example.test/s3cret", interval_minutes=5, **state)
    )
    await db.flush()
    page = await _page(db)
    assert said in page
    assert "Call it now" in page
    form = await _page(db, "/alerting/outside-watch")
    assert "Now an address at https://hc.example.test" in form
    assert "s3cret" not in page + form
