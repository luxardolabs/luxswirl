"""Every page, route and insight that can meet a heartbeat or the built-in row that owns it."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.config import settings
from app.core.rate_limit import limiter
from app.crud.agent_crud import AgentCRUD
from app.main import app
from app.models.check_model import Check
from app.models.status_page_model import StatusPage
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.services.core.heartbeat_core_service import (
    HeartbeatCoreService,
)
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_check,
    make_notification_provider,
)
from fixtures.heartbeats import (
    ADMIN,
    DAY,
    bearer,
    job_call,
    make_heartbeat,
    stored_result,
    watch_all,
)
from fixtures.outbox import decide_in, deliver_in
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    limiter.reset()
    yield
    rate_limit.reset_ping_limits()
    limiter.reset()


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c


async def test_explain_alerts_says_that_a_covering_alert_would_tell(
    db: AsyncSession, client: AsyncClient, wire: Wire
) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(db)
    explained = api_body(
        await client.get(
            f"{ADMIN}/checks/{check_id}/alerts", headers=await bearer(db, "viewer")
        )
    )
    # The control: it does tell.
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await decide_in(db)
    await deliver_in(db)
    assert wire.told() == ["down"]
    assert explained["alerts"][0]["held_by"] == []
    assert explained["would_tell"] is True


async def test_fleet_health_is_not_healthy_while_a_heartbeat_is_down(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    who = await bearer(db, "viewer")
    beat = api_body(await client.get(f"{ADMIN}/heartbeats/{check_id}", headers=who))
    assert beat["latest_status"] == "down"

    health = api_body(await client.get(f"{ADMIN}/checks/fleet-health", headers=who))
    assert health["healthy"] is False, health


@pytest.mark.parametrize("hours", [24, 6])
async def test_what_happened_names_a_heartbeat_that_is_down(
    db: AsyncSession, client: AsyncClient, hours: int
) -> None:
    """Down ten hours; 24 is the control."""
    check_id, _ = await make_heartbeat(db)
    await stored_result(db, check_id, timedelta(hours=10), error="No call")
    found = api_body(
        await client.get(
            f"{ADMIN}/checks/outages",
            params={"hours": hours},
            headers=await bearer(db, "viewer"),
        )
    )
    assert [o["check_id"] for o in found["outages"]] == [str(check_id)]


async def test_no_job_is_given_to_the_built_in_row(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    who = await bearer(db, "editor")
    results = api_body(
        await client.get(f"{ADMIN}/checks/{check_id}/results", headers=who)
    )
    server = results["items"][0]["agent_id"]
    body = {
        "job_type": "network_scan",
        "agent_id": server,
        "params": {"subnet": "192.0.2.0/30"},
    }
    # The control: an agent that does not exist is a 404.
    none = await client.post(
        f"{ADMIN}/jobs", json=body | {"agent_id": str(uuid4())}, headers=who
    )
    assert none.status_code == 404, none.text
    made = await client.post(f"{ADMIN}/jobs", json=body, headers=who)
    assert made.status_code in (404, 422), made.text


async def test_no_other_route_reaches_the_built_in_row(
    db: AsyncSession, client: AsyncClient
) -> None:
    await make_heartbeat(db)
    server = await AgentCRUD.get_or_create_server_agent(db)
    who = await bearer(db, "admin")
    one = f"{ADMIN}/agents/{server}"
    answers = {
        "get": await client.get(one, headers=who),
        "patch": await client.patch(one, json={"tags": ["x"]}, headers=who),
        "delete": await client.delete(one, headers=who),
        "key": await client.post(f"{one}/key", headers=who),
        "regenerate": await client.post(f"{one}/key/regenerate", headers=who),
        "revoke": await client.delete(f"{one}/key", headers=who),
        "export": await client.get(f"{one}/checks/export", headers=who),
        "import": await client.post(
            f"{one}/checks/import",
            json={"checks": [{"name": "a", "check_type": "ping", "target": "h"}]},
            headers=who,
        ),
        "check": await client.post(
            f"{ADMIN}/checks",
            json={
                "agent_id": str(server),
                "display_name": "p",
                "check_type": "ping",
                "target": "192.0.2.1",
            },
            headers=who,
        ),
        **{
            verb: await client.post(f"{one}/{verb}", headers=who)
            for verb in (
                "approve",
                "reject",
                "pause",
                "resume",
                "disable",
                "enable",
                "archive",
                "restore",
                "force-reload",
            )
        },
    }
    reached = {k: r.status_code for k, r in answers.items() if r.status_code < 400}
    broke = {k: r.text for k, r in answers.items() if r.status_code >= 500}
    assert not reached and not broke, (reached, broke)


async def test_no_page_offers_the_built_in_row_as_an_agent(db: AsyncSession) -> None:
    await make_heartbeat(db)
    db.add(make_agent(agent_name="attic"))
    await db.flush()
    seen = {}
    async with web_client_as(db, "admin") as web:
        for path in (
            "/agents",
            "/jobs",
            "/jobs/create-form",
            "/dashboard",
            "/checks/create-form",
            "/alerts/create-form",
        ):
            page = await web.get(path)
            assert page.status_code == 200, (path, page.status_code)
            seen[path] = ("attic" in page.text, "LuxSwirl server" in page.text)
    # The dashboard's row of the heartbeat may name its owner.
    seen.pop("/dashboard")
    assert not [path for path, (_, shown) in seen.items() if shown], seen


async def test_no_read_of_the_admin_api_breaks(
    db: AsyncSession, client: AsyncClient
) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(db, tags=["t"])
    for failed in (False, True, False):
        await HeartbeatCoreService.record_call(db, token, job_call(failed=failed))
        await decide_in(db)
        await deliver_in(db)
    server = await AgentCRUD.get_or_create_server_agent(db)
    answers = {}
    for role in ("admin", "viewer"):
        who = await bearer(db, role)
        for path in (
            "/checks",
            f"/checks?agent_id={server}",
            "/checks/count",
            f"/checks/{check_id}",
            f"/checks/{check_id}/dependents",
            f"/checks/{check_id}/results",
            f"/checks/{check_id}/history",
            f"/checks/{check_id}/summary",
            f"/checks/{check_id}/alerts",
            "/checks/outages?hours=24",
            "/checks/fleet-health",
            "/alerts",
            "/notification-logs",
            f"/notification-logs?check_id={check_id}",
            "/heartbeats?status=up&tag=t&search=night",
            "/agents",
            "/jobs",
            "/status-pages",
        ):
            resp = await client.get(f"{ADMIN}{path}", headers=who)
            if role == "viewer" or not path.startswith("/heartbeats"):
                assert token not in resp.text, path
            answers[(role, path)] = resp.status_code
    broke = {k: v for k, v in answers.items() if v not in (200, 404)}
    assert not broke, broke


@pytest.mark.parametrize(
    "body",
    [
        {"tags": None},
        {"description": None},
        {"tags": [], "description": ""},
        {"display_name": "x" * 255, "description": "y" * 1000},
        {},
        {"display_name": "nightly\u0000"},
        {"period_seconds": 31 * DAY, "grace_seconds": 7 * DAY},
    ],
)
async def test_no_change_breaks(
    db: AsyncSession, client: AsyncClient, body: dict[str, Any]
) -> None:
    check_id, _ = await make_heartbeat(db, tags=["a"], description="d")
    resp = await client.patch(
        f"{ADMIN}/heartbeats/{check_id}", json=body, headers=await bearer(db, "editor")
    )
    assert resp.status_code in (200, 422), resp.text
    again = await client.get(f"{ADMIN}/heartbeats", headers=await bearer(db, "viewer"))
    assert again.status_code == 200, again.text


async def test_no_web_page_breaks_or_shows_a_viewer_the_address(
    db: AsyncSession,
) -> None:
    check_id, token = await make_heartbeat(db, tags=["t"])
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    server = await AgentCRUD.get_or_create_server_agent(db)
    answers = {}
    for role in ("viewer", "admin"):
        async with web_client_as(db, role) as web:
            for path in (
                "/dashboard",
                "/dashboard?search=nightly",
                "/dashboard?check_type=heartbeat",
                f"/dashboard?agent_id={server}",
                "/dashboard/summary",
                f"/check/{check_id}",
                f"/check/{check_id}?hours=168",
                f"/checks/{check_id}/edit-form",
                f"/checks/{check_id}/clone-form",
                f"/checks/{check_id}/dependents",
                f"/heartbeats/{check_id}/edit",
                "/notification-logs",
            ):
                resp = await web.get(path)
                answers[(role, path)] = resp.status_code
                if role == "viewer":
                    assert token not in resp.text, path
    broke = {k: v for k, v in answers.items() if v >= 500}
    assert not broke, broke


async def test_no_log_line_holds_the_address(
    db: AsyncSession, client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    made = api_body(
        await client.post(
            f"{ADMIN}/heartbeats",
            json={"display_name": "n", "period_seconds": DAY},
            headers=await bearer(db, "editor"),
        )
    )
    token = made["ping_path"].rsplit("/", 1)[1]
    await client.post(made["ping_path"])
    await client.post(made["ping_path"] + "x")
    ours = [
        r.getMessage() + json.dumps(r.__dict__, default=str)
        for r in caplog.records
        if r.name.startswith(("app", "luxswirl"))
    ]
    assert not [line for line in ours if token in line]


async def test_a_spoofed_forwarded_address_opens_no_new_count(
    client: AsyncClient, db: AsyncSession
) -> None:
    codes = []
    for n in range(35):
        resp = await client.post(
            "/api/v1/ping/luxswirl_hb_" + "0" * 64,
            headers={"X-Forwarded-For": f"203.0.113.{n}, 198.51.100.7"},
        )
        codes.append(resp.status_code)
    assert codes[0] == 404 and codes[-1] == 429, codes


async def test_the_alert_form_offers_a_heartbeat(db: AsyncSession) -> None:
    """The guide: "Put any other [alert] on it in Settings, Alerts"."""
    check_id, _ = await make_heartbeat(db)
    agent = make_agent()
    db.add(agent)
    await db.flush()
    plain = make_check(agent_id=agent.id)
    db.add(plain)
    await db.flush()
    async with web_client_as(db, "editor") as web:
        form = await web.get("/alerts/create-form")
    # The control: a check an agent runs is offered.
    assert str(plain.id) in form.text
    assert str(check_id) in form.text


async def test_a_public_page_shows_it_and_no_secret(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(
        db, tags=["t"], description="calls the vault"
    )
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    db.add(
        StatusPage(
            name="ops",
            slug="ops",
            is_public=True,
            items=[
                {"type": "check", "check_id": str(check_id), "order": 0},
                {
                    "type": "group",
                    "name": "g",
                    "order": 1,
                    "filter": {"tags": ["t"]},
                },
            ],
        )
    )
    await db.flush()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as visitor:
        page = await visitor.get(
            app.url_path_for("public_status_pages.show", slug="ops")
        )
    assert page.status_code == 200, page.text
    assert "nightly" in page.text
    assert token not in page.text and "LuxSwirl server" not in page.text


@pytest.mark.parametrize("action", ["disable", "enable", "delete"])
async def test_the_web_bulk_bar_takes_one(db: AsyncSession, action: str) -> None:
    check_id, _ = await make_heartbeat(db)
    agent = make_agent()
    db.add(agent)
    await db.flush()
    async with web_client_as(db, "editor") as web:
        resp = await web.post(
            "/checks/bulk-action",
            data={
                "action": action,
                "check_ids": [str(check_id)],
                "select_all": "false",
            },
        )
        toggled = await web.post(f"/checks/{check_id}/toggle")
        updated = await web.post(
            f"/checks/{check_id}/update",
            data={
                "display_name": "nightly",
                "check_type": "ping",
                "target": "192.0.2.1",
                "interval": "60",
                "timeout": "10",
            },
        )
        cloned = await web.post(
            f"/checks/{check_id}/clone",
            data={
                "display_name": "c",
                "check_type": "ping",
                "target": "192.0.2.1",
                "interval": "60",
                "timeout": "10",
                "agent_id": str(agent.id),
            },
        )
        codes = [r.status_code for r in (resp, toggled, updated, cloned)]
        assert codes[0] < 400 and codes[1] < 400, codes
        assert codes[2:] == [422, 422], (codes, updated.text, cloned.text)
    check = await db.get(Check, check_id, populate_existing=True)
    assert check is not None
    assert (check.check_type, check.interval_seconds, check.target) == (
        "heartbeat",
        DAY,
        "heartbeat",
    )


async def test_a_viewer_reads_no_address_typed_into_a_description(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db)
    await HeartbeatCoreService.update(
        db,
        check_id,
        HeartbeatUpdate(description=f"curl -X POST https://m.test/api/v1/ping/{token}"),
    )
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    api = await client.get(
        f"{ADMIN}/heartbeats/{check_id}", headers=await bearer(db, "viewer")
    )
    async with web_client_as(db, "viewer") as web:
        panel = await web.get(f"/check/{check_id}")
        board = await web.get("/dashboard")
    assert token not in api.text + panel.text + board.text


async def test_the_jobs_page_names_no_built_in_row(
    db: AsyncSession, client: AsyncClient
) -> None:
    await make_heartbeat(db)
    server = await AgentCRUD.get_or_create_server_agent(db)
    made = await client.post(
        f"{ADMIN}/jobs",
        json={
            "job_type": "network_scan",
            "agent_id": str(server),
            "params": {"subnet": "192.0.2.0/30"},
        },
        headers=await bearer(db, "editor"),
    )
    async with web_client_as(db, "viewer") as web:
        page = await web.get("/jobs")
    assert "LuxSwirl server" not in page.text, made.status_code


async def test_an_agent_that_takes_the_built_in_name_is_refused_not_broken(
    db: AsyncSession, client: AsyncClient
) -> None:
    await make_heartbeat(db)
    real = make_agent(agent_name="attic")
    db.add(real)
    await db.flush()
    resp = await client.patch(
        f"{ADMIN}/agents/{real.id}",
        json={"agent_name": "LuxSwirl server"},
        headers=await bearer(db, "admin"),
    )
    assert resp.status_code in (409, 422), resp.text


async def test_a_test_send_carries_a_heartbeats_result(
    worker_db: Any, wire: Wire
) -> None:
    async with worker_db() as s:
        check_id, token = await make_heartbeat(s)
        await HeartbeatCoreService.record_call(s, token, job_call(failed=True))
        provider = make_notification_provider(
            config={"post_url": "https://example.test/hook"}
        )
        s.add(provider)
        await s.commit()
        provider_id = provider.id
    sent, error = await NotificationCoreService.test_provider(
        provider_id, check_id=check_id
    )
    assert (sent, error) == (True, None)
    assert token not in repr(wire.got)
