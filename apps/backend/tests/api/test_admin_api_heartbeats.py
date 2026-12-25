"""Heartbeats over the admin API: made, read, changed and deleted on routes of their
own, and left out of the check routes, whose published contract does not know them."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.main import app
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.mcp_wire import user_with_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BEATS = "/api/v1/admin/heartbeats"
CHECKS = "/api/v1/admin/checks"
NIGHTLY = {"display_name": "nightly backup", "period_seconds": 86_400}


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


async def _as(
    db: AsyncSession, role: str, scopes: list[str] | None = None
) -> dict[str, str]:
    _, token = await user_with_token(db, role, scopes or ["*"])
    return {"Authorization": f"Bearer {token}"}


async def _make(client: AsyncClient, who: dict[str, str], **over: Any) -> dict:
    resp = await client.post(BEATS, json={**NIGHTLY, **over}, headers=who)
    assert resp.status_code == 201, resp.text
    return api_body(resp)


async def test_one_is_made_called_and_read(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    made = await _make(client, editor, tags=["backup"], grace_seconds=600)

    assert (made["latest_status"], made["last_call_at"]) == ("unknown", None)
    assert (await client.post(made["ping_path"])).status_code == 200

    beat = api_body(await client.get(f"{BEATS}/{made['id']}", headers=editor))
    assert (beat["latest_status"], beat["success_rate_24h"]) == ("up", 100.0)
    assert (beat["period_seconds"], beat["grace_seconds"]) == (86_400, 600)
    assert beat["last_call_at"] is not None
    # Its results are its check's.
    results = await client.get(f"{CHECKS}/{made['id']}/results", headers=editor)
    assert [r["success"] for r in api_body(results)["items"]] == [True]


async def test_a_viewer_is_not_shown_the_address(
    db: AsyncSession, client: AsyncClient
) -> None:
    made = await _make(client, await _as(db, "editor"))
    viewer = await _as(db, "viewer")

    one = await client.get(f"{BEATS}/{made['id']}", headers=viewer)
    page = await client.get(BEATS, headers=viewer)

    assert api_body(one)["ping_path"] is None
    assert [b["id"] for b in api_body(page)["items"]] == [made["id"]]
    token = made["ping_path"].rsplit("/", 1)[1]
    assert token not in one.text + page.text


@pytest.mark.parametrize(
    ("role", "scopes"), [("viewer", ["*"]), ("editor", ["checks:read"])]
)
async def test_only_an_editor_changes_one(
    db: AsyncSession, client: AsyncClient, role: str, scopes: list[str]
) -> None:
    made = await _make(client, await _as(db, "editor"))
    who = await _as(db, role, scopes)
    one = f"{BEATS}/{made['id']}"

    for call in (
        client.post(BEATS, json=NIGHTLY | {"display_name": "x"}, headers=who),
        client.patch(one, json={"enabled": False}, headers=who),
        client.post(f"{one}/replace-address", headers=who),
        client.delete(one, headers=who),
    ):
        assert (await call).status_code == 403


async def test_a_new_address_ends_the_old_one(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    made = await _make(client, editor)

    fresh = api_body(
        await client.post(f"{BEATS}/{made['id']}/replace-address", headers=editor)
    )

    assert fresh["ping_path"] != made["ping_path"]
    assert (await client.post(made["ping_path"])).status_code == 404
    assert (await client.post(fresh["ping_path"])).status_code == 200


async def test_a_change_never_brings_it_down_by_itself(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    made = await _make(client, editor)
    await client.post(made["ping_path"])
    # It called three hours ago.
    ago = utc_now() - timedelta(hours=3)
    await HeartbeatCRUD.move_deadline(db, UUID(made["id"]), ago, ago)

    changed = await client.patch(
        f"{BEATS}/{made['id']}",
        json={"period_seconds": 3_600, "grace_seconds": 600, "display_name": "hourly"},
        headers=editor,
    )

    assert changed.status_code == 200, changed.text
    beat = api_body(changed)
    assert (beat["display_name"], beat["period_seconds"]) == ("hourly", 3_600)
    row = await HeartbeatCRUD.get(db, UUID(made["id"]))
    assert row is not None
    assert row.due_at > utc_now() + timedelta(minutes=9)


@pytest.mark.parametrize(
    "body",
    [
        {"period_seconds": 59},
        {"period_seconds": 32 * 86_400},
        {"grace_seconds": 5},
        {"display_name": ""},
        {"target": "https://example.com"},
        {"agent_id": str(uuid4())},
    ],
)
async def test_what_it_does_not_have_is_refused(
    db: AsyncSession, client: AsyncClient, body: dict[str, Any]
) -> None:
    editor = await _as(db, "editor")
    resp = await client.post(BEATS, json={**NIGHTLY, **body}, headers=editor)
    assert resp.status_code == 422


async def test_two_of_one_name_are_refused(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    await _make(client, editor)
    again = await client.post(BEATS, json=NIGHTLY, headers=editor)
    assert again.status_code == 409


async def test_the_check_routes_do_not_know_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    made = await _make(client, editor, tags=["t"])
    agent = make_agent()
    db.add(agent)
    await db.flush()
    plain = make_check(agent_id=agent.id, tags=["t"])
    db.add(plain)
    await db.flush()
    one = f"{CHECKS}/{made['id']}"

    listed = api_body(await client.get(CHECKS, params={"tag": "t"}, headers=editor))
    assert [c["id"] for c in listed["items"]] == [str(plain.id)]
    for call in (
        client.get(one, headers=editor),
        client.patch(one, json={"enabled": False}, headers=editor),
        client.post(f"{one}/enable", headers=editor),
        client.post(f"{one}/clone", json={}, headers=editor),
        client.delete(one, headers=editor),
    ):
        assert (await call).status_code == 404
    for path in (f"{BEATS}/{plain.id}", f"{BEATS}/{uuid4()}"):
        assert (await client.get(path, headers=editor)).status_code == 404
        assert (await client.delete(path, headers=editor)).status_code == 404
    assert await db.get(Check, plain.id) is not None


async def test_it_depends_on_no_check_and_none_on_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    made = await _make(client, editor)
    agent = make_agent()
    db.add(agent)
    await db.flush()
    plain = make_check(agent_id=agent.id)
    db.add(plain)
    await db.flush()

    for parent, child in ((made["id"], str(plain.id)), (str(plain.id), made["id"])):
        resp = await client.put(
            f"{CHECKS}/{parent}/dependents", json={"check_ids": [child]}, headers=editor
        )
        assert resp.status_code in (404, 422), resp.text
    resp = await client.patch(
        f"{CHECKS}/{plain.id}",
        json={"depends_on_check_id": made["id"]},
        headers=editor,
    )
    assert resp.status_code == 422


async def test_a_bulk_change_leaves_its_own_settings_alone(
    db: AsyncSession, client: AsyncClient
) -> None:
    made = await _make(client, await _as(db, "editor"))
    agent = make_agent()
    db.add(agent)
    await db.flush()
    ids = [UUID(made["id"])]

    slower = await CheckCoreService.bulk_modify(
        db, ids, CheckUpdate(interval_seconds=60), actor_is_admin=True
    )
    moved = await CheckCoreService.bulk_modify(
        db, ids, CheckUpdate(), agent.id, actor_is_admin=True
    )
    tagged = await CheckCoreService.bulk_modify(
        db, ids, CheckUpdate(tags=["ok"]), actor_is_admin=True
    )

    assert (slower["failure_count"], moved["failure_count"]) == (1, 1)
    assert tagged["success_count"] == 1
    check = await db.get(Check, ids[0], populate_existing=True)
    assert check is not None
    assert (check.interval_seconds, check.tags) == (86_400, ["ok"])
    assert check.agent_id != agent.id


async def test_deleting_it_ends_its_address(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    made = await _make(client, editor)
    await client.post(made["ping_path"])

    gone = await client.delete(f"{BEATS}/{made['id']}", headers=editor)

    assert gone.status_code == 204
    assert (await client.post(made["ping_path"])).status_code == 404


async def test_an_assistant_does_all_of_it(db: AsyncSession) -> None:
    token = (await make_mcp_token(db, "editor", ["checks:read", "checks:write"]))[1]
    viewer = (await make_mcp_token(db, "viewer", ["checks:read"]))[1]

    async with mcp_client(token) as mcp:
        made = await mcp.call("create_heartbeat", NIGHTLY)
        await mcp.call(
            "update_heartbeat",
            {"check_id": made["id"], "changes": {"grace_seconds": 900}},
        )
        one = await mcp.call("get_heartbeat", {"check_id": made["id"]})
        moved = await mcp.call("replace_heartbeat_address", {"check_id": made["id"]})
        assert "list_heartbeats" in await mcp.refused(
            "list_checks", {"check_type": "heartbeat"}
        )
        async with mcp_client(viewer) as reads:
            listed = await reads.call("list_heartbeats", {"search": "nightly"})
        await mcp.call("delete_heartbeat", {"check_id": made["id"]})
        assert (await mcp.call("list_heartbeats"))["items"] == []

    assert one["grace_seconds"] == 900
    assert moved["ping_path"] != made["ping_path"]
    assert [b["ping_path"] for b in listed["items"]] == [None]
