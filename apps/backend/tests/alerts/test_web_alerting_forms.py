"""What the web forms of alerting show is what they change.

An alert's providers are changed where the alert is; a new alert starts from the
defaults in Settings; a provider's rate limit can be set where the provider is.
"""

from __future__ import annotations

import re
from uuid import UUID

import pytest
from app.models.alert_model import Alert
from app.models.notification_provider_model import NotificationProvider
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import (
    make_alert,
    make_alert_notification_mapping,
    make_notification_provider,
)
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _alert_with_two(
    db: AsyncSession,
) -> tuple[Alert, NotificationProvider, NotificationProvider]:
    """An alert sent through the first of two providers."""
    alert = make_alert(is_global=True)
    ours, other = make_notification_provider(), make_notification_provider()
    db.add_all([alert, ours, other])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=ours.id
        )
    )
    await db.flush()
    return alert, ours, other


async def _providers(db: AsyncSession, alert: Alert) -> set[UUID]:
    provider_ids, _ = await AlertCoreService.get_mapped_ids(db, alert.id)
    return set(provider_ids)


def _ticked(page: str) -> set[str]:
    """The providers whose box is ticked."""
    boxes = re.findall(r'<input[^>]*name="provider_[^>]*>', page)
    return {
        re.findall(r'value="([^"]*)"', box)[0]
        for box in boxes
        if re.search(r"\schecked", box)
    }


async def test_an_alerts_providers_are_changed_on_its_form(db: AsyncSession) -> None:
    alert, ours, other = await _alert_with_two(db)
    async with web_client_as(db, "editor") as web:
        page = (await web.get(f"/alerts/{alert.id}/edit-form")).text
        shown = re.findall(r'name="shown_providers" value="([^"]*)"', page)
        saved = await web.post(
            f"/alerts/{alert.id}/update",
            data={
                "name": alert.name,
                "is_enabled": "true",
                "shown_providers": shown,
                f"provider_{other.id}": str(other.id),
            },
        )

    assert _ticked(page) == {str(ours.id)}
    assert saved.status_code == 200, saved.text[:300]
    assert await _providers(db, alert) == {other.id}


async def test_a_provider_attached_since_the_form_was_drawn_stays(
    db: AsyncSession,
) -> None:
    alert, ours, other = await _alert_with_two(db)
    async with web_client_as(db, "editor") as web:
        await AlertCoreService.set_providers(db, alert.id, [ours.id, other.id])
        saved = await web.post(
            f"/alerts/{alert.id}/update",
            data={
                "name": alert.name,
                "is_enabled": "true",
                "shown_providers": [str(ours.id)],
            },
        )

    assert saved.status_code == 200, saved.text[:300]
    assert await _providers(db, alert) == {other.id}


@pytest.mark.parametrize("case", ["control", "deleted-and-ticked", "not-an-id"])
async def test_the_alert_form_with_providers_that_changed(
    db: AsyncSession, case: str
) -> None:
    """The form was drawn, then the provider ticked on it was deleted."""
    alert, ours, other = await _alert_with_two(db)
    shown = [str(ours.id), str(other.id)]
    if case == "deleted-and-ticked":
        ours.soft_delete()
        await db.flush()
    async with web_client_as(db, "editor") as web:
        saved = await web.post(
            f"/alerts/{alert.id}/update",
            data={
                "name": "renamed",
                "is_enabled": "true",
                "shown_providers": ["zzz"] if case == "not-an-id" else shown,
                f"provider_{ours.id}": str(ours.id),
                f"provider_{other.id}": str(other.id),
            },
        )
    ids, _ = await AlertCoreService.get_mapped_ids(db, alert.id)
    assert saved.status_code == (400 if case == "not-an-id" else 200), saved.text[:300]
    if case != "not-an-id":
        assert other.id in ids
        await db.refresh(alert)
        assert alert.name == "renamed"


async def test_a_form_that_lists_no_provider_changes_none(db: AsyncSession) -> None:
    alert, ours, _ = await _alert_with_two(db)
    async with web_client_as(db, "editor") as web:
        saved = await web.post(
            f"/alerts/{alert.id}/update",
            data={"name": alert.name, "is_enabled": "true"},
        )

    assert saved.status_code == 200, saved.text[:300]
    assert await _providers(db, alert) == {ours.id}


def _value(page: str, name: str) -> str:
    """The value the page's one field of that name is drawn with."""
    (field,) = re.findall(rf'<input[^>]*\sname="{name}"[^>]*>', page)
    return re.findall(r'\svalue="([^"]*)"', field)[0]


async def test_a_new_alert_starts_from_the_defaults_in_settings(
    db: AsyncSession,
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    async with web_client_as(db, "editor") as web:
        before = (await web.get("/alerts/create-form")).text
        await SettingsCoreService.set_setting(
            db, "alert.default_consecutive_failures", 5
        )
        await SettingsCoreService.set_setting(
            db, "alert.default_latency_threshold", 250
        )
        after = (await web.get("/alerts/create-form")).text

    assert _value(before, "trigger_consecutive_failures") == "3"
    assert _value(after, "trigger_consecutive_failures") == "5"
    assert _value(after, "trigger_threshold_value") == "250"


async def test_a_providers_rate_limit_is_set_and_cleared_on_its_form(
    db: AsyncSession,
) -> None:
    form = {
        "provider_type": "webhook",
        "friendly_name": "Hook",
        "config_post_url": "https://example.test/hook",
        "is_enabled": "true",
    }
    async with web_client_as(db, "editor") as web:
        made = await web.post(
            "/notification-providers/create",
            data={**form, "rate_limit_count": "7", "rate_limit_window_minutes": "30"},
        )
        assert made.status_code == 200, made.text[:300]
        provider = (await db.scalars(select(NotificationProvider))).one()
        stored = (provider.rate_limit_count, provider.rate_limit_window_minutes)

        page = (await web.get(f"/notification-providers/{provider.id}/edit-form")).text
        left_out = await web.post(
            f"/notification-providers/{provider.id}/update", data=form
        )
        await db.refresh(provider)
        kept = provider.rate_limit_count
        cleared = await web.post(
            f"/notification-providers/{provider.id}/update",
            data={**form, "rate_limit_count": "", "rate_limit_window_minutes": "30"},
        )

    assert stored == (7, 30)
    (box,) = re.findall(r'<input[^>]*name="rate_limit_count"[^>]*>', page)
    assert 'value="7"' in box
    assert [left_out.status_code, cleared.status_code] == [200, 200]
    assert kept == 7
    await db.refresh(provider)
    assert provider.rate_limit_count is None


async def test_the_provider_form_says_what_its_tick_does(db: AsyncSession) -> None:
    async with web_client_as(db, "editor") as web:
        page = (
            await web.get("/notification-providers/create-form?provider_type=webhook")
        ).text

    assert "new monitors" not in page
    assert "Its box is ticked on the form of each new alert" in page
