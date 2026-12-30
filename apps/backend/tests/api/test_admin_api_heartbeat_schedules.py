"""Heartbeats on a schedule over the admin API and MCP: made, read, previewed, changed
and handed out."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from fixtures.envelope import api_body
from fixtures.heartbeats import bearer
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BEATS = "/api/v1/admin/heartbeats"
WEEKDAYS = {
    "type": "on_calendar",
    "lines": ["Mon..Fri 02:00", "Sat *-*~7/1 04:00 America/New_York"],
    "time_zone": "Asia/Kolkata",
}
NIGHTLY = {"display_name": "nightly", "schedule": WEEKDAYS, "tags": ["backup"]}


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def test_one_is_made_and_read_with_its_next_times(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await bearer(db, "editor")
    made = await client.post(BEATS, json=NIGHTLY, headers=editor)
    assert made.status_code == 201, made.text
    beat = api_body(made)

    assert beat["schedule"] == WEEKDAYS
    assert len(beat["next_times"]) == 5
    first = datetime.fromisoformat(beat["next_times"][0])
    assert datetime.fromisoformat(beat["due_at"]) == first + timedelta(hours=1)
    listed = api_body(await client.get(BEATS, headers=editor))["items"]
    assert [one["next_times"] for one in listed] == [beat["next_times"]]


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"display_name": "x"}, "period_seconds or schedule"),
        (NIGHTLY | {"period_seconds": 3600}, "period_seconds or schedule"),
        (NIGHTLY | {"schedule": {"type": "cron", "lines": ["nightly"]}}, "five fields"),
        (
            NIGHTLY | {"schedule": {"type": "on_calendar", "lines": ["2020-*-*"]}},
            "never comes again",
        ),
    ],
)
async def test_what_cannot_be_waited_for_is_refused(
    db: AsyncSession, client: AsyncClient, body: dict[str, Any], why: str
) -> None:
    resp = await client.post(BEATS, json=body, headers=await bearer(db, "editor"))
    assert resp.status_code == 422
    assert why in resp.text


@pytest.mark.parametrize(
    "changes",
    [
        {"schedule": None},
        {"period_seconds": None},
        {"period_seconds": 3600, "schedule": WEEKDAYS},
    ],
)
async def test_a_change_leaves_one_of_the_two(
    db: AsyncSession, client: AsyncClient, changes: dict[str, Any]
) -> None:
    editor = await bearer(db, "editor")
    made = api_body(await client.post(BEATS, json=NIGHTLY, headers=editor))
    one = f"{BEATS}/{made['id']}"
    assert (await client.patch(one, json=changes, headers=editor)).status_code == 422
    every = await client.patch(
        one, json={"schedule": None, "period_seconds": 3600}, headers=editor
    )
    assert every.status_code == 200, every.text
    beat = api_body(every)
    assert (beat["schedule"], beat["next_times"]) == (None, [])
    assert beat["period_seconds"] == 3600


async def test_anyone_who_may_read_previews_a_line(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await bearer(db, "viewer", "checks:read")
    preview = f"{BEATS}/schedule-preview"
    shown = await client.get(preview, params=WEEKDAYS, headers=viewer)
    assert shown.status_code == 200, shown.text
    times = [
        datetime.fromisoformat(at).utcoffset() for at in api_body(shown)["next_times"]
    ]
    assert len(times) == 5
    assert timedelta(hours=5, minutes=30) in times

    for line, why in (("*:*:*", "more than once a minute"), ("*/5", "*:0/5")):
        refused = await client.get(
            preview, params={"type": "on_calendar", "lines": line}, headers=viewer
        )
        assert refused.status_code == 422
        assert why in refused.text


async def test_its_settings_make_the_same_one_again(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await bearer(db, "editor")
    for body in (NIGHTLY, {"display_name": "hourly", "period_seconds": 3600}):
        made = api_body(await client.post(BEATS, json=body, headers=editor))
        one = f"{BEATS}/{made['id']}"
        resp = await client.get(f"{one}/export", headers=editor)
        assert resp.status_code == 200, resp.text
        assert "luxswirl_hb_" not in resp.text
        settings_of_it = api_body(resp)
        assert (await client.delete(one, headers=editor)).status_code == 204
        again = await client.post(BEATS, json=settings_of_it, headers=editor)
        assert again.status_code == 201, again.text
        kept = ("display_name", "period_seconds", "schedule", "grace_seconds", "tags")
        assert {name: api_body(again)[name] for name in kept} == {
            name: made[name] for name in kept
        }


async def test_an_assistant_does_all_of_it(db: AsyncSession) -> None:
    editor = (await make_mcp_token(db, "editor", ["checks:read", "checks:write"]))[1]
    viewer = (await make_mcp_token(db, "viewer", ["checks:read"]))[1]
    cron = {"type": "cron", "lines": ["@daily"], "time_zone": "Europe/London"}

    async with mcp_client(viewer) as mcp:
        shown = await mcp.call("preview_heartbeat_schedule", cron)
        assert "five fields" in await mcp.refused(
            "preview_heartbeat_schedule", {"type": "cron", "lines": ["daily"]}
        )
    async with mcp_client(editor) as mcp:
        made = await mcp.call("create_heartbeat", NIGHTLY)
        changed = await mcp.call(
            "update_heartbeat", {"check_id": made["id"], "changes": {"schedule": cron}}
        )
        out = await mcp.call("export_heartbeat", {"check_id": made["id"]})

    assert changed["next_times"] == shown["next_times"]
    assert (out["schedule"], out["period_seconds"]) == (cron, None)
