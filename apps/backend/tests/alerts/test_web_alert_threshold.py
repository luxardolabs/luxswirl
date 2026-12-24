"""The web alert form keeps the threshold an alert is stored with: any number of
milliseconds, as the server's own rule takes it."""

from __future__ import annotations

import re

import pytest
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_alert
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("stored", [0, 0.5, 1000, 1000.0, 1234.56])
async def test_a_threshold_saved_untouched_is_kept(
    db: AsyncSession, stored: float
) -> None:
    alert = make_alert(
        trigger_type="threshold",
        trigger_config={"metric": "latency_ms", "operator": ">", "value": stored},
    )
    db.add(alert)
    await db.flush()
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(f"/alerts/{alert.id}/edit-form")
        (field,) = re.findall(r"<input[^>]*trigger_threshold_value[^>]*>", page.text)
        (shown,) = re.findall(r' value="([^"]*)"', field)
        saved = await web.post(
            f"/alerts/{alert.id}/update",
            data={
                "name": alert.name,
                "is_enabled": "true",
                "trigger_threshold_operator": ">",
                "trigger_threshold_value": shown,
            },
        )
    assert saved.status_code == 200, saved.text[:300]
    await db.refresh(alert)

    assert alert.trigger_config["value"] == stored
    assert ' min="' not in field


@pytest.mark.parametrize("typed", ["nan", "inf", "fast"])
async def test_a_threshold_that_is_no_number_is_refused(
    db: AsyncSession, typed: str
) -> None:
    async with await forms._signed_in(db, "admin") as web:
        refused = await web.post(
            "/alerts/create",
            data={
                "name": "slow",
                "trigger_type": "threshold",
                "trigger_threshold_value": typed,
            },
        )

    assert refused.status_code == 400, refused.text[:300]
