"""The heartbeat form's schedule: typed, previewed, saved and drawn again."""

from __future__ import annotations

import pytest
from app.models.check_model import Check
from app.models.heartbeat_model import Heartbeat
from fixtures.heartbeats import make_heartbeat
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# What a browser posts: the fields of the choices not made are disabled.
TYPED = {
    "display_name": "nightly",
    "runs": "on_calendar",
    "calendar_lines": "OnCalendar=Mon..Fri 02:00\r\n\r\nSat 04:00\r\n",
    "time_zone": "Europe/London",
    "grace": "1",
    "grace_unit": "hours",
    "enabled": "true",
}
STORED = {
    "type": "on_calendar",
    "lines": ["Mon..Fri 02:00", "Sat 04:00"],
    "time_zone": "Europe/London",
}


async def test_the_form_saves_a_schedule_and_draws_it_again(db: AsyncSession) -> None:
    async with web_client_as(db, "editor") as client:
        made = await client.post("/heartbeats", data=TYPED)
        assert made.status_code == 200, made.text
        beat = await db.scalar(select(Heartbeat))
        assert beat is not None
        assert beat.schedule == STORED
        form = await client.get(f"/heartbeats/{beat.check_id}/edit")
        panel = await client.get(f"/check/{beat.check_id}")
        every = await client.post(
            f"/heartbeats/{beat.check_id}",
            data=TYPED | {"runs": "every", "period": "2", "period_unit": "hours"},
        )

    assert ">\nMon..Fri 02:00\nSat 04:00</textarea>" in form.text
    assert form.text.count("02:00 (UTC") >= 3
    assert "Mon..Fri 02:00; Sat 04:00 (Europe/London), up to 1 h late" in panel.text
    assert every.status_code == 200, every.text
    beat = await db.get(Heartbeat, beat.check_id, populate_existing=True)
    check = await db.get(Check, beat.check_id if beat else None)
    assert beat is not None and check is not None
    assert (beat.schedule, check.interval_seconds) == (None, 7_200)


@pytest.mark.parametrize(
    ("typed", "why"),
    [
        ({"runs": "cron", "cron_line": "at night"}, "five fields"),
        ({"calendar_lines": "2020-*-*"}, "never comes again"),
        ({"calendar_lines": ""}, "at least 1"),
        ({"runs": "sometimes"}, "cron"),
        ({"runs": "every"}, "how often"),
    ],
)
async def test_what_cannot_be_saved_is_said(
    db: AsyncSession, typed: dict[str, str], why: str
) -> None:
    async with web_client_as(db, "editor") as client:
        resp = await client.post("/heartbeats", data=TYPED | typed)
    assert resp.status_code == 422
    assert why in resp.text
    assert await db.scalar(select(Heartbeat.check_id)) is None


@pytest.mark.parametrize(
    ("typed", "shown"),
    [
        ({}, "The next five times are shown here"),
        ({"runs": "cron", "time_zone": "UTC"}, "The next five times are shown here"),
        (
            {"runs": "cron", "cron_line": "30 2 * * *", "time_zone": "Asia/Kolkata"},
            "02:30 (UTC+05:30)",
        ),
        ({"runs": "cron", "cron_line": "<b>", "time_zone": "UTC"}, "&lt;b&gt;"),
        (
            {"runs": "on_calendar", "calendar_lines": "2020-*-*", "time_zone": "UTC"},
            "never comes again",
        ),
        ({"runs": "cron", "cron_line": "@daily", "time_zone": "x"}, "not a time zone"),
    ],
)
async def test_a_line_is_answered_as_it_is_typed(
    db: AsyncSession, typed: dict[str, str], shown: str
) -> None:
    async with web_client_as(db, "editor") as client:
        resp = await client.get("/heartbeats/schedule-preview", params=typed)
    assert resp.status_code == 200
    assert shown in resp.text


async def test_the_preview_is_an_editor_s(db: AsyncSession) -> None:
    async with web_client_as(db, "viewer") as client:
        resp = await client.get("/heartbeats/schedule-preview")
    assert resp.status_code in (204, 307)


async def test_the_panel_says_that_a_schedule_has_run_out(db: AsyncSession) -> None:
    check_id, _ = await make_heartbeat(db)
    beat = await db.get(Heartbeat, check_id)
    assert beat is not None
    beat.schedule = STORED | {"lines": ["2020-01-01"]}
    await db.flush()
    async with web_client_as(db, "editor") as client:
        panel = await client.get(f"/check/{check_id}")
    assert "Its schedule has no time left" in panel.text
