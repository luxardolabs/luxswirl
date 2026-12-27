"""Maintenance windows on the admin API and MCP: read by any token, changed by an
editor, held to a schedule that can be, and answered with how much they cover."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.enum_model import UserRole
from app.models.maintenance_window_model import MaintenanceWindow
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core import maintenance_window_core_service as service
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import make_scene, open_wire
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from fixtures.maintenance import close_window, open_window, release_in
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

WINDOWS = "/api/v1/admin/maintenance-windows"
PATCH_NIGHT = {"name": "Patch night", "duration_minutes": 240, "tags": ["hypervisor"]}
WEEKLY = {
    "name": "Sunday restarts",
    "kind": "weekly",
    "days": ["sunday", "monday", "sunday"],
    "start_time": "02:30",
    "duration_minutes": 90,
    "time_zone": "Europe/London",
    "tags": ["web"],
}


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _as(
    db: AsyncSession, role: str, scopes: list[str] | None = None
) -> dict[str, str]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=scopes or ["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def _hosts(db: AsyncSession, count: int, *, tags: list[str]) -> list[Agent]:
    """Agents with these tags, each running two checks, one of them switched off."""
    agents = [make_agent(tags=tags) for _ in range(count)]
    db.add_all(agents)
    await db.flush()
    for agent in agents:
        db.add_all(
            [
                make_check(agent_id=agent.id),
                make_check(agent_id=agent.id, enabled=False),
            ]
        )
    await db.flush()
    return agents


async def test_a_patch_night_over_thirty_hosts(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _hosts(db, 30, tags=["hypervisor"])
    await _hosts(db, 2, tags=["other"])
    made = await client.post(WINDOWS, headers=await _as(db, "editor"), json=PATCH_NIGHT)
    assert made.status_code == 201, made.text
    window = api_body(made)
    assert window["covers_now"] == {"checks": 30, "checks_in_part": 0, "agents": 30}
    assert window["state"] == "open"
    length = datetime.fromisoformat(window["closes_at"]) - datetime.fromisoformat(
        window["opens_at"]
    )
    assert length == timedelta(hours=4)

    read = await client.get(
        f"{WINDOWS}/{window['id']}", headers=await _as(db, "viewer")
    )
    assert api_body(read) == window


async def test_what_a_window_covers_is_counted_once(
    client: AsyncClient, db: AsyncSession
) -> None:
    """By tag, by agent, by name and below: one check many ways, and one in part."""
    hosts = await _hosts(db, 2, tags=["rack-1"])
    top = make_check(agent_id=hosts[0].id, tags=["rack-1"])
    db.add(top)
    await db.flush()
    middle = make_check(agent_id=hosts[1].id, depends_on_check_id=top.id)
    elsewhere = make_agent()
    db.add_all([middle, elsewhere])
    await db.flush()
    below = make_check(agent_id=elsewhere.id, depends_on_check_id=middle.id)
    shared = make_check(
        agent_id=elsewhere.id,
        assignment_mode="replicate",
        agent_selector={"agent_ids": [hosts[0].agent_name, elsewhere.agent_name]},
    )
    db.add_all([below, shared])
    await db.flush()
    editor = await _as(db, "editor")
    body = {
        "name": "rack 1",
        "duration_minutes": 60,
        "tags": ["rack-1"],
        "agent_ids": [str(hosts[0].id)],
        "check_ids": [str(top.id), str(top.id)],
    }
    window = api_body(await client.post(WINDOWS, headers=editor, json=body))
    assert window["covers_now"] == {"checks": 4, "checks_in_part": 1, "agents": 2}
    assert window["check_ids"] == [str(top.id)]
    changed = await client.patch(
        f"{WINDOWS}/{window['id']}", headers=editor, json={"include_dependents": True}
    )
    assert api_body(changed)["covers_now"]["checks"] == 5


async def test_a_weekly_window_is_kept_by_its_own_clock(
    client: AsyncClient, db: AsyncSession
) -> None:
    editor = await _as(db, "editor")
    window = api_body(await client.post(WINDOWS, headers=editor, json=WEEKLY))
    assert window["days"] == ["monday", "sunday"]
    assert (window["starts_at"], window["ends_at"]) == (None, None)
    assert window["covers_now"]["checks"] == 0

    longer = await client.patch(
        f"{WINDOWS}/{window['id']}", headers=editor, json={"duration_minutes": 120}
    )
    assert api_body(longer)["days"] == ["monday", "sunday"]
    once = await client.patch(
        f"{WINDOWS}/{window['id']}",
        headers=editor,
        json={"kind": "once", "duration_minutes": 30},
    )
    assert once.status_code == 200, once.text
    assert (api_body(once)["days"], api_body(once)["state"]) == ([], "open")


BAD: list[tuple[dict[str, Any], str]] = [
    ({"tags": []}, "covers"),
    ({"tags": [" "]}, "body.tags"),
    ({"name": " "}, "body.name"),
    ({"name": "a\nb"}, "body.name"),
    ({"duration_minutes": None}, "ends_at"),
    ({"ends_at": "2999-01-01T00:00:00Z"}, "either"),
    ({"duration_minutes": 0}, "duration_minutes"),
    ({"duration_minutes": 100_000}, "duration_minutes"),
    ({"starts_at": "2027-01-01T00:00:00"}, "timezone"),
    ({"starts_at": "9999-12-31T23:59:59Z"}, "5 years"),
    ({"starts_at": "0001-01-01T00:00:00+14:00"}, "5 years"),
    ({"starts_at": "2020-01-01T00:00:00Z"}, "5 years"),
    ({"duration_minutes": None, "ends_at": "2020-01-01T00:00:00Z"}, "after"),
    ({"duration_minutes": None, "ends_at": "2999-01-01T00:00:00Z"}, "31 days"),
    ({"time_zone": "Mars/Base"}, "body.time_zone"),
    ({"time_zone": "../../etc/passwd"}, "body.time_zone"),
    ({"days": ["monday"]}, "starts_at"),
    ({"show_on_status_pages": True}, "public_text"),
    ({"check_ids": [str(uuid4())]}, "No check has the id"),
    ({"agent_ids": [str(uuid4())]}, "No agent has the id"),
    ({"enabled": True}, "extra_forbidden"),
]
BAD_WEEKLY: list[tuple[dict[str, Any], str]] = [
    ({"days": []}, "days"),
    ({"days": ["someday"]}, "days"),
    ({"start_time": "24:00"}, "start_time"),
    ({"start_time": "2:30"}, "start_time"),
    ({"start_time": None}, "start_time"),
    ({"ends_at": "2027-01-01T00:00:00Z"}, "weekly"),
]


@pytest.mark.parametrize(
    ("body", "says"),
    [({**PATCH_NIGHT, **change}, says) for change, says in BAD]
    + [({**WEEKLY, **change}, says) for change, says in BAD_WEEKLY],
)
async def test_a_window_that_cannot_be_is_refused(
    client: AsyncClient, db: AsyncSession, body: dict[str, Any], says: str
) -> None:
    refused = await client.post(WINDOWS, headers=await _as(db, "editor"), json=body)
    assert refused.status_code == 422, refused.text
    assert says in refused.text


async def test_a_change_is_held_to_what_a_new_window_is(
    client: AsyncClient, db: AsyncSession
) -> None:
    editor = await _as(db, "editor")
    window = api_body(await client.post(WINDOWS, headers=editor, json=PATCH_NIGHT))
    path = f"{WINDOWS}/{window['id']}"
    for change in (
        {"tags": []},
        {"tags": None},
        {"ends_at": "2020-01-01T00:00:00Z"},
        {"kind": "weekly"},
        {"days": ["monday"]},
        {"show_on_status_pages": True},
    ):
        refused = await client.patch(path, headers=editor, json=change)
        assert refused.status_code == 422, (change, refused.text)
    assert api_body(await client.get(path, headers=editor)) == window

    later = utc_now() + timedelta(hours=6)
    moved = await client.patch(
        path, headers=editor, json={"ends_at": later.isoformat()}
    )
    assert datetime.fromisoformat(api_body(moved)["closes_at"]) == later
    assert api_body(moved)["opens_at"] == window["opens_at"]


async def test_end_now_closes_this_opening_alone(
    client: AsyncClient, db: AsyncSession
) -> None:
    editor = await _as(db, "editor")
    every_day = [
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    ]
    start = (utc_now() - timedelta(minutes=30)).strftime("%H:%M")
    weekly = {
        **WEEKLY,
        "days": every_day,
        "start_time": start,
        "time_zone": "UTC",
        "duration_minutes": 120,
    }
    for body, then in ((PATCH_NIGHT, "over"), (weekly, "upcoming")):
        window = api_body(await client.post(WINDOWS, headers=editor, json=body))
        assert window["state"] == "open"
        path = f"{WINDOWS}/{window['id']}"
        ended = await client.post(f"{path}/end", headers=editor)
        assert api_body(ended)["state"] == then
        again = await client.post(f"{path}/end", headers=editor)
        assert again.status_code == 409
        renamed = await client.patch(path, headers=editor, json={"name": "done"})
        assert api_body(renamed)["state"] == then


async def test_the_list_puts_what_is_open_first(
    client: AsyncClient, db: AsyncSession
) -> None:
    await open_window(db, name="over", since=90, left=-30, tags=["a"])
    await open_window(db, name="long over", since=900, left=-300, tags=["a"])
    await open_window(db, name="later", since=-600, left=900, tags=["a"])
    await open_window(db, name="soon", since=-60, left=90, tags=["a"])
    await open_window(db, name="open", tags=["a"])
    viewer = await _as(db, "viewer")

    async def names(**query: Any) -> list[str]:
        answer = await client.get(WINDOWS, headers=viewer, params=query)
        return [window["name"] for window in api_body(answer)["items"]]

    order = ["open", "soon", "later", "over", "long over"]
    assert await names() == order
    pages = [await names(page=page, per_page=2) for page in (1, 2, 3, 4)]
    assert pages == [order[:2], order[2:4], order[4:], []]
    assert await names(state="over") == order[3:]
    assert await names(state="upcoming") == order[1:3]


async def test_the_windows_that_are_not_over_are_limited(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_LIVE_WINDOWS", 1)
    editor = await _as(db, "editor")
    await open_window(db, name="over", since=90, left=-30, tags=["a"])
    first = api_body(await client.post(WINDOWS, headers=editor, json=PATCH_NIGHT))
    refused = await client.post(WINDOWS, headers=editor, json=PATCH_NIGHT)
    assert refused.status_code == 422
    gone = await client.delete(f"{WINDOWS}/{first['id']}", headers=editor)
    assert gone.status_code == 204
    missing = await client.get(f"{WINDOWS}/{first['id']}", headers=editor)
    assert missing.status_code == 404
    assert (
        await client.post(WINDOWS, headers=editor, json=PATCH_NIGHT)
    ).status_code == 201


@pytest.mark.parametrize(
    ("role", "scopes"),
    [("viewer", ["*"]), ("editor", ["alerts:read"]), ("editor", ["checks:*"])],
)
async def test_a_change_takes_an_editor_and_alerts_write(
    client: AsyncClient, db: AsyncSession, role: str, scopes: list[str]
) -> None:
    window = await open_window(db, tags=["a"])
    headers = await _as(db, role, scopes)
    path = f"{WINDOWS}/{window.id}"
    tries = [
        await client.post(WINDOWS, headers=headers, json=PATCH_NIGHT),
        await client.patch(path, headers=headers, json={"name": "x"}),
        await client.post(f"{path}/end", headers=headers),
        await client.delete(path, headers=headers),
    ]
    assert [answer.status_code for answer in tries] == [403] * 4
    reads = "alerts:read" in scopes or scopes == ["*"]
    listed = await client.get(WINDOWS, headers=headers)
    assert listed.status_code == (200 if reads else 403)


async def test_over_mcp(db: AsyncSession) -> None:
    await _hosts(db, 3, tags=["hypervisor"])
    token = (await make_mcp_token(db, "editor", ["*"]))[1]
    async with mcp_client(token) as mcp:
        window = await mcp.call("create_maintenance_window", PATCH_NIGHT)
        assert window["covers_now"]["checks"] == 3
        by_id = {"window_id": window["id"]}
        assert (await mcp.call("get_maintenance_window", by_id)) == window
        listed = await mcp.call("list_maintenance_windows", {"state": "open"})
        assert [each["id"] for each in listed["items"]] == [window["id"]]
        changed = await mcp.call(
            "update_maintenance_window", {**by_id, "changes": {"name": "Tonight"}}
        )
        assert changed["name"] == "Tonight"
        assert (await mcp.call("end_maintenance_window", by_id))["state"] == "over"
        await mcp.rpc(
            "tools/call", {"name": "delete_maintenance_window", "arguments": by_id}
        )
    assert await db.get(MaintenanceWindow, UUID(window["id"])) is None

    viewer = (await make_mcp_token(db, "viewer", ["*:read"]))[1]
    async with mcp_client(viewer) as mcp:
        shown = {name for name in await mcp.tools() if "maintenance_window" in name}
    assert shown == {"list_maintenance_windows", "get_maintenance_window"}


# ── What was held, seen without looking told ─────────────────────────────────


async def test_the_answers_name_the_window(db: AsyncSession) -> None:
    for wire in open_wire():
        scene = await make_scene(db)
        window = await open_window(db, checks=[scene.check.id], name="Docker move")
        now = utc_now()
        agent = scene.agents[0]
        await scene.report(agent, now - timedelta(minutes=30), False)
        await scene.report(agent, now - timedelta(minutes=29), True)
        await scene.report(agent, now - timedelta(minutes=10), False)

        said = await InsightCoreService.what_happened(db, UserRole.VIEWER, 1, limit=10)
        assert [(o.told, o.held_by) for o in said.outages] == [
            (False, ["maintenance: Docker move"])
        ] * 2
        assert [(h.about, h.held_until is None) for h in said.held] == [
            (scene.check.display_name, True),
            (scene.check.display_name, False),
        ]
        explained = await InsightCoreService.explain_alerts(
            db, UserRole.VIEWER, scene.check.id
        )
        assert explained.would_tell is False
        assert explained.alerts[0].held_by == ["maintenance: Docker move"]

        await close_window(db, window)
        await release_in(db)
        assert wire.told() == ["down"]
        await db.delete(window)
        await db.flush()
        said = await InsightCoreService.what_happened(db, UserRole.VIEWER, 1, limit=10)
        assert [(o.told, o.held_by) for o in said.outages] == [
            (True, ["maintenance: Docker move"]),
            (False, ["maintenance: Docker move"]),
        ]
        explained = await InsightCoreService.explain_alerts(
            db, UserRole.VIEWER, scene.check.id
        )
        assert explained.would_tell is True


async def test_a_held_agents_silence_is_listed(db: AsyncSession) -> None:
    scene = await make_scene(
        db, alert={"trigger_type": "agent_offline", "trigger_config": {}}
    )
    scene.agents[0].last_seen = utc_now() - timedelta(hours=1)
    await open_window(db, agents=[scene.agents[0].id])
    await SilenceAlertCoreService.evaluate(db)
    said = await InsightCoreService.what_happened(db, UserRole.VIEWER, 1, limit=10)
    assert [(h.about, h.held_by) for h in said.held] == [
        (scene.agents[0].agent_name, "maintenance: patch night")
    ]
