"""Every call a heartbeat's job makes is kept, within a bound, and read by role: over its
own address, the admin API, MCP, /metrics and the check's panel."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.heartbeat_token import heartbeat_digest
from app.core.rate_limit import limiter
from app.main import app
from app.models.enum_model import HeartbeatCallKind, UserRole
from app.models.heartbeat_run_model import HeartbeatRun
from app.schemas.heartbeat_activity_schema import CALLS_KEPT
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.services.core import heartbeat_activity_core_service as activity
from app.services.core.heartbeat_activity_core_service import (
    HeartbeatActivityCoreService,
)
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    registry,
)
from fixtures.envelope import api_body
from fixtures.heartbeats import HOUR, bearer, make_heartbeat, set_calls
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BEATS = "/api/v1/admin/heartbeats"


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    limiter.reset()
    yield
    rate_limit.reset_ping_limits()
    limiter.reset()


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.9", 5000)),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"User-Agent": "curl/8.9"},
    ) as c:
        yield c


async def _post(
    client: AsyncClient, token: str, end: str = "", body: bytes = b""
) -> int:
    answer = await client.post(f"/api/v1/ping/{token}{end}", content=body)
    return answer.status_code


async def test_each_kind_of_call_is_kept_with_where_it_came_from(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db)
    rid = uuid4()
    assert await _post(client, token, f"/start?rid={rid}") == 200
    assert await _post(client, token, "/log", b"halfway") == 200
    assert await _post(client, token, f"/0?rid={rid}", b"all well") == 200
    assert await _post(client, token, "/3", b"password=hunter2 refused") == 200
    assert await _post(client, token, "/fail") == 200
    assert await _post(client, token) == 200

    editor = await bearer(db, "editor")
    page = api_body(await client.get(f"{BEATS}/{check_id}/calls", headers=editor))
    kinds = [(call["kind"], call["exit_status"]) for call in page["items"]]
    assert kinds == [
        ("success", None),
        ("fail", None),
        ("exit", 3),
        ("exit", 0),
        ("log", None),
        ("start", None),
    ]
    assert {call["source_address"] for call in page["items"]} == {"203.0.113.9"}
    assert {call["user_agent"] for call in page["items"]} == {"curl/8.9"}
    assert [call["has_text"] for call in page["items"]] == [
        False,
        False,
        True,
        True,
        True,
        False,
    ]
    failed = page["items"][2]
    assert failed["failure"] == "The job failed, with exit status 3"
    one = f"{BEATS}/{check_id}/calls/{failed['id']}"
    assert api_body(await client.get(one, headers=editor))["text"] == (
        "password=*** refused"
    )
    notes = await client.get(f"{BEATS}/{check_id}/calls?kind=log", headers=editor)
    assert api_body(notes)["total"] == 1

    (run,) = api_body(await client.get(f"{BEATS}/{check_id}/runs", headers=editor))[
        "items"
    ]
    assert (run["run_id"], run["state"], run["exit_status"]) == (
        str(rid),
        "succeeded",
        0,
    )


@pytest.mark.parametrize("end", ["/256", "/-1", "/start?rid=7", "/stop"])
async def test_what_is_no_call_is_refused(
    db: AsyncSession, client: AsyncClient, end: str
) -> None:
    check_id, token = await make_heartbeat(db)
    assert await _post(client, token, end) in (404, 422)
    page = await HeartbeatActivityCoreService.list_calls(
        db, UserRole.ADMIN, check_id, page=1, per_page=5
    )
    assert page.total == 0


@pytest.mark.parametrize("end", ["/start", "/log", "/0"])
async def test_only_a_post_is_a_call(
    db: AsyncSession, client: AsyncClient, end: str
) -> None:
    _, token = await make_heartbeat(db)
    assert (await client.get(f"/api/v1/ping/{token}{end}")).status_code == 405
    assert await _post(client, "luxswirl_hb_" + "0" * 64, end) == 404


async def test_a_viewer_reads_when_and_what_it_meant_alone(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db)
    await _post(client, token, "/fail", b"the reason")
    viewer = await bearer(db, "viewer")

    listed = await client.get(f"{BEATS}/{check_id}/calls", headers=viewer)
    (call,) = api_body(listed)["items"]
    one = await client.get(f"{BEATS}/{check_id}/calls/{call['id']}", headers=viewer)

    assert (call["kind"], call["has_text"]) == ("fail", True)
    assert api_body(one)["text"] is None
    for secret in ("the reason", "203.0.113.9", "curl/8.9"):
        assert secret not in listed.text + one.text


async def test_a_call_is_read_through_its_own_heartbeat(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db)
    other_id, _ = await make_heartbeat(db, display_name="other")
    await _post(client, token)
    editor = await bearer(db, "editor")
    page = api_body(await client.get(f"{BEATS}/{check_id}/calls", headers=editor))
    call_id = page["items"][0]["id"]

    for path in (f"{other_id}/calls/{call_id}", f"{uuid4()}/calls", f"{uuid4()}/runs"):
        assert (await client.get(f"{BEATS}/{path}", headers=editor)).status_code == 404


async def test_what_is_kept_has_a_bound(
    db: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert CALLS_KEPT == 1_000
    monkeypatch.setattr(activity, "CALLS_KEPT", 4)
    monkeypatch.setattr(activity, "RUNS_KEPT", 2)
    monkeypatch.setattr(activity, "TEXT_KEPT_BYTES", 200)
    check_id, token = await make_heartbeat(db)
    other_id, other = await make_heartbeat(db, display_name="other")
    await _post(client, other, "/log", b"a" * 90)
    for _ in range(3):
        await _post(client, token, f"/start?rid={uuid4()}")
        await _post(client, token, "/log", b"b" * 90)

    calls = await HeartbeatActivityCoreService.newest_calls(
        db, UserRole.EDITOR, check_id, 50
    )
    assert len(calls) == 4
    notes = [call for call in calls if call.kind is HeartbeatCallKind.LOG]
    assert [bool(call.text) for call in notes] == [True, True]
    await _post(client, token, "/log", b"c" * 90)
    calls = await HeartbeatActivityCoreService.newest_calls(
        db, UserRole.EDITOR, check_id, 50
    )
    # The oldest text went, and its call says that there was one.
    kept = [(call.sent_text, call.has_text) for call in calls if call.sent_text]
    assert kept == [(True, True), (True, True), (True, False)]
    runs = await HeartbeatActivityCoreService.list_runs(
        db, check_id, page=1, per_page=9
    )
    assert runs.total == 2
    # Another's are left alone.
    (untouched,) = await HeartbeatActivityCoreService.newest_calls(
        db, UserRole.EDITOR, other_id, 9
    )
    assert untouched.text == "a" * 90


async def test_notes_never_spend_what_a_failure_may_say(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db)
    # All but one of the hour's texts, which a minute's calls would not spend.
    for _ in range(rate_limit.PING_NOTES - 1):
        assert rate_limit.may_keep_ping_note(heartbeat_digest(token))
    for _ in range(2):
        await _post(client, token, "/log", b"note")
    await _post(client, token, "/fail", b"the reason")

    failed, past, within = await HeartbeatActivityCoreService.newest_calls(
        db, UserRole.EDITOR, check_id, 3
    )
    assert failed.text == "the reason"
    assert (past.text, past.sent_text, within.text) == (None, True, "note")


async def test_the_settings_and_the_standing_are_served(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await bearer(db, "editor")
    body = {
        "display_name": "nightly",
        "period_seconds": 86_400,
        "max_run_seconds": 7_200,
        "tell_unusual_runs": True,
        "must_contain": ["OK"],
        "must_not_contain": ["ERROR"],
    }
    made = api_body(await client.post(BEATS, json=body, headers=editor))
    assert {key: made[key] for key in body} == body
    one = f"{BEATS}/{made['id']}"
    token = made["ping_path"].rsplit("/", 1)[1]
    await _post(client, token, "", b"OK")
    await set_calls(db, UUID(made["id"]), due=timedelta(minutes=5), called=None)

    now = api_body(await client.get(one, headers=editor))
    assert (now["late"], now["latest_status"]) == (True, "up")
    assert now["running_since"] is None
    health = api_body(
        await client.get("/api/v1/admin/checks/fleet-health", headers=editor)
    )
    assert [beat["check_id"] for beat in health["late"]] == [made["id"]]
    assert (health["counts"]["checks_up"], health["down"]) == (1, [])

    await _post(client, token, "/start")
    now = api_body(await client.get(one, headers=editor))
    assert (now["late"], now["running_since"] is not None) == (False, True)

    cleared = {"max_run_seconds": None, "must_contain": None}
    after = api_body(await client.patch(one, json=cleared, headers=editor))
    assert (after["max_run_seconds"], after["must_contain"]) == (None, [])
    assert after["must_not_contain"] == ["ERROR"]
    for bad in (
        {"max_run_seconds": 59},
        {"must_contain": [""]},
        {"must_contain": ["x"] * 11},
        {"tell_unusual_runs": None},
    ):
        refused = await client.patch(one, json=bad, headers=editor)
        assert refused.status_code == 422, bad


async def test_the_tools_read_the_same(db: AsyncSession, client: AsyncClient) -> None:
    check_id, token = await make_heartbeat(db)
    await _post(client, token, "/start")
    await _post(client, token, "/fail", b"the reason")
    for role, text in (("editor", "the reason"), ("viewer", None)):
        _, api_token = await make_mcp_token(db, role, ["checks:read"])
        async with mcp_client(api_token) as mcp:
            args: dict[str, Any] = {"check_id": str(check_id)}
            calls = await mcp.call("list_heartbeat_calls", {**args, "kind": "fail"})
            call_id = calls["items"][0]["id"]
            call = await mcp.call("get_heartbeat_call", {**args, "call_id": call_id})
            runs = await mcp.call("list_heartbeat_runs", args)
        assert call["text"] == text
        assert [run["state"] for run in runs["items"]] == ["failed"]


async def test_the_last_run_time_is_a_metric(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db, display_name="timed")
    labels = {
        "agent": "LuxSwirl server",
        "check": "timed",
        "type": "heartbeat",
        "target": "heartbeat",
    }

    async def shown() -> float | None:
        await MetricsCollectorCoreService.refresh_agent_status(db)
        return registry.get_sample_value("luxswirl_heartbeat_run_seconds", labels)

    await _post(client, token)
    assert await shown() is None
    await _post(client, token, "/start")
    await db.execute(
        update(HeartbeatRun)
        .where(HeartbeatRun.check_id == check_id)
        .values(started_at=utc_now() - timedelta(seconds=90))
    )
    await _post(client, token)
    assert await shown() == pytest.approx(90, abs=5)


async def test_the_panel_lists_them_as_the_reader_may_read_them(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, token = await make_heartbeat(db, grace_seconds=HOUR)
    for _ in range(2):
        await _post(client, token, "/start")
        await _post(client, token, "/0", b"<b>copied</b>")
    await set_calls(db, check_id, due=timedelta(minutes=5), called=None)

    pages = {}
    for role in ("editor", "viewer"):
        async with web_client_as(db, role) as web:
            pages[role] = (await web.get(f"/check/{check_id}")).text
            board = (await web.get("/dashboard")).text
    for page in pages.values():
        assert "Exit status 0" in page
        assert "Running since" not in page
        assert "Late: up" in page
        assert 'data-shown="0 s"' in page
    assert "&lt;b&gt;copied&lt;/b&gt;" in pages["editor"]
    assert "203.0.113.9" in pages["editor"]
    assert "copied" not in pages["viewer"]
    assert "203.0.113.9" not in pages["viewer"]
    assert "Its call is due, and still within its grace" in board

    await _post(client, token, "/start")
    async with web_client_as(db, "viewer") as web:
        running = (await web.get(f"/check/{check_id}")).text
    assert "Running since" in running
    assert "Late: up" not in running


async def test_the_panel_says_what_is_held_to_and_what_is_no_longer_kept(
    db: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(activity, "TEXT_KEPT_BYTES", 100)
    check_id, token = await make_heartbeat(
        db, max_run_seconds=90 * 60, must_contain=["OK"], tell_unusual_runs=True
    )
    for _ in range(2):
        await _post(client, token, "/log", b"n" * 90)
    await HeartbeatCoreService.update(db, check_id, HeartbeatUpdate(enabled=False))

    async with web_client_as(db, "editor") as web:
        page = (await web.get(f"/check/{check_id}")).text

    assert "One run may take 1 h 30 min. Its text must have: OK." in page
    assert "A run unlike the others is a failure." in page
    assert "What it sent is no longer kept" in page
    assert "Disabled: a missed call goes unnoticed" in page


async def test_the_form_keeps_and_clears_what_runs_are_held_to(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, _ = await make_heartbeat(db, max_run_seconds=2 * HOUR, must_contain=["A"])
    form = {
        "display_name": "nightly",
        "period": "1",
        "period_unit": "days",
        "grace": "1",
        "grace_unit": "hours",
        "enabled": "true",
        "max_run": "90",
        "max_run_unit": "minutes",
        "tell_unusual_runs": "true",
        "must_contain": "OK\r\n\r\n done ",
        "must_not_contain": "",
    }
    editor = await bearer(db, "editor")

    async def stored() -> tuple[object, ...]:
        beat = api_body(await client.get(f"{BEATS}/{check_id}", headers=editor))
        return (
            beat["max_run_seconds"],
            beat["tell_unusual_runs"],
            beat["must_contain"],
        )

    async with web_client_as(db, "editor") as web:
        page = (await web.get(f"/heartbeats/{check_id}/edit")).text
        assert 'value="2"' in page
        saved = await web.post(f"/heartbeats/{check_id}", data=form)
        assert saved.status_code == 200, saved.text
        assert await stored() == (5_400, True, ["OK", "done"])
        blank = {"max_run": "", "must_contain": "", "tell_unusual_runs": "false"}
        saved = await web.post(f"/heartbeats/{check_id}", data=form | blank)
        assert saved.status_code == 200, saved.text
        assert await stored() == (None, False, [])
