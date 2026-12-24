"""Saving the web alert form changes what the form shows, and nothing else."""

from __future__ import annotations

import re
from typing import Any

import pytest
from app.models.alert_model import Alert
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_alert
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _alert(db: AsyncSession, trigger: str, config: dict[str, Any]) -> Alert:
    alert = make_alert(trigger_type=trigger, trigger_config=config)
    db.add(alert)
    await db.flush()
    return alert


async def _save(web: AsyncClient, alert: Alert, **typed: str | None) -> Response:
    """The edit form sent as a browser sends it, with `typed` over what it shows
    (None: the box unticked)."""
    page = await web.get(f"/alerts/{alert.id}/edit-form")
    data: dict[str, str] = {"name": "renamed", "is_enabled": "true"}
    for tag in re.findall(r"<input[^>]*name=\"trigger_[^>]*>", page.text):
        (name,) = re.findall(r' name="([^"]*)"', tag)
        (value,) = re.findall(r' value="([^"]*)"', tag)
        if 'type="checkbox"' in tag and not re.search(r"\schecked", tag):
            continue
        data[name] = value
    for name, value in typed.items():
        data.pop(name, None)
        if value is not None:
            data[name] = value
    return await web.post(f"/alerts/{alert.id}/update", data=data)


@pytest.mark.parametrize(
    ("trigger", "config"),
    [
        ("status_change", {"on_status": ["error"], "consecutive_failures": 2}),
        (
            "status_change",
            {"on_status": ["error", "success"], "consecutive_failures": 2},
        ),
        # Stored before the input refused it.
        ("status_change", {"on_status": ["success"], "consecutive_failures": 2}),
        ("ssl_cert_expiry", {"days_thresholds": [7, 30]}),
        ("ssl_cert_expiry", {"days_thresholds": [1, 3, 30]}),
        ("ssl_cert_expiry", {"days_thresholds": [45]}),
        ("no_data", {"missed_intervals": 5, "check_filters": {"tags": ["prod"]}}),
    ],
)
async def test_a_rename_keeps_the_trigger(
    db: AsyncSession, trigger: str, config: dict[str, Any]
) -> None:
    alert = await _alert(db, trigger, config)
    async with await forms._signed_in(db, "admin") as web:
        saved = await _save(web, alert)
    assert saved.status_code == 200, saved.text[:300]
    await db.refresh(alert)

    assert alert.name == "renamed"
    assert alert.trigger_config == config


@pytest.mark.parametrize(
    ("stored", "kept"),
    [(["error", "success"], ["error", "success"]), (["success"], ["error"])],
)
async def test_a_new_count_of_failures_keeps_a_status_it_can_fire_on(
    db: AsyncSession, stored: list[str], kept: list[str]
) -> None:
    alert = await _alert(
        db, "status_change", {"on_status": stored, "consecutive_failures": 2}
    )
    async with await forms._signed_in(db, "admin") as web:
        saved = await _save(web, alert, trigger_consecutive_failures="5")
    assert saved.status_code == 200, saved.text[:300]
    await db.refresh(alert)

    assert alert.trigger_config == {"on_status": kept, "consecutive_failures": 5}


async def test_a_day_the_form_shows_can_be_unticked_but_not_the_last(
    db: AsyncSession,
) -> None:
    alert = await _alert(db, "ssl_cert_expiry", {"days_thresholds": [3, 30]})
    async with await forms._signed_in(db, "admin") as web:
        one = await _save(web, alert, trigger_days_threshold_3=None)
        assert one.status_code == 200, one.text[:300]
        await db.refresh(alert)
        assert alert.trigger_config == {"days_thresholds": [30]}

        none = await _save(web, alert, trigger_days_threshold_30=None)
        made = await web.post(
            "/alerts/create", data={"name": "cert", "trigger_type": "ssl_cert_expiry"}
        )

    assert [none.status_code, made.status_code] == [400, 400]
    await db.refresh(alert)
    assert alert.trigger_config == {"days_thresholds": [30]}


@pytest.mark.parametrize(("length", "status"), [(500, 200), (501, 400)])
async def test_a_subject_its_column_cannot_hold_is_refused(
    db: AsyncSession, length: int, status: int
) -> None:
    alert = await _alert(db, "no_data", {"missed_intervals": 3})
    async with await forms._signed_in(db, "admin") as web:
        saved = await _save(web, alert, custom_subject="s" * length)

    assert saved.status_code == status, saved.text[:300]
