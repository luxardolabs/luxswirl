"""A heartbeat's later outages: its deadline once enabled, when each is told, and what
the insights, the MCP tools and Prometheus say of them."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.alert_model import Alert
from app.models.heartbeat_model import Heartbeat
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    check_success,
)
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from fixtures.alert_scene import Wire, make_scene, open_wire
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from fixtures.heartbeats import (
    ADMIN,
    DAY,
    HOUR,
    bearer,
    job_call,
    make_heartbeat,
    minute_pass,
    set_calls,
    stored_result,
    watch_all,
)
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.outbox import decide_in, deliver_in
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

FORM = {
    "display_name": "nightly",
    "period": "1",
    "period_unit": "days",
    "grace": "1",
    "grace_unit": "hours",
    "tags": "",
    "description": "",
    "enabled": "true",
}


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


async def _set_enabled(db: AsyncSession, check_id: UUID, *, enabled: bool) -> None:
    done = await CheckCoreService.bulk_set_enabled(
        db, [check_id], enabled=enabled, actor_is_admin=False
    )
    assert done["success_count"] == 1, done
    db.expire_all()


async def _age_log(db: AsyncSession, by: timedelta) -> None:
    """As if every notification had been written `by` earlier."""
    await db.flush()
    await db.execute(
        update(NotificationLog)
        .values(
            sent_at=NotificationLog.sent_at - by,
            delivered_at=NotificationLog.delivered_at - by,
        )
        .execution_options(synchronize_session=False)
    )
    db.expire_all()


@pytest.mark.parametrize(
    "second_save", [{"description": "see the runbook"}, {"grace": "2"}]
)
async def test_a_grace_changed_after_enabling_keeps_the_whole_wait(
    db: AsyncSession, second_save: dict[str, str]
) -> None:
    """Disabled for a week, enabled on the form, then saved once more. The guide:
    "once enabled again, it is waited for from then". The first save is the control."""
    check_id, _ = await make_heartbeat(db, enabled=False)
    await set_calls(db, check_id, due=-timedelta(days=6), called=-timedelta(days=7))
    async with web_client_as(db, "editor") as web:
        for change in ({}, second_save):
            saved = await web.post(f"/heartbeats/{check_id}", data=FORM | change)
            assert saved.status_code == 200, saved.text
    db.expire_all()

    # A nightly job's next run is up to a day away: nothing is late in three hours.
    assert await minute_pass(db, utc_now() + timedelta(hours=3)) == []


async def test_enabled_and_changed_in_one_save_in_an_outage(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id, _ = await make_heartbeat(db)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    assert await minute_pass(db) == [check_id]
    await _set_enabled(db, check_id, enabled=False)
    resp = await client.patch(
        f"{ADMIN}/heartbeats/{check_id}",
        json={"enabled": True, "period_seconds": 2 * DAY},
        headers=await bearer(db, "editor"),
    )
    beat = api_body(resp)
    assert beat["latest_status"] == "unknown", beat
    due = datetime.fromisoformat(beat["due_at"])
    assert due > utc_now() + timedelta(days=2, minutes=59), beat
    row = await db.get(Heartbeat, check_id, populate_existing=True)
    assert row is not None and row.last_success is None


async def test_a_bulk_enable_of_a_mixture(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    off, _ = await make_heartbeat(db, display_name="off", enabled=False)
    on, on_token = await make_heartbeat(db, display_name="on")
    await HeartbeatCoreService.record_call(db, on_token, job_call(failed=False))
    await set_calls(db, on, due=timedelta(hours=5), called=-timedelta(hours=20))
    await set_calls(db, off, due=-timedelta(hours=5), called=None)
    plain = make_check(agent_id=agent.id, enabled=False)
    script = make_check(
        agent_id=agent.id, enabled=False, check_type="synthetic", script_code="pass"
    )
    db.add_all([plain, script])
    await db.flush()
    ids = [off, on, plain.id, script.id, uuid4()]
    done = await CheckCoreService.bulk_set_enabled(
        db, ids, enabled=True, actor_is_admin=False
    )
    assert (done["success_count"], done["failure_count"]) == (3, 2), done
    db.expire_all()
    beats = {i: await db.get(Heartbeat, i, populate_existing=True) for i in (off, on)}
    assert beats[off] is not None and beats[on] is not None
    assert beats[off].due_at > utc_now() + timedelta(hours=24)
    # One already enabled keeps its deadline and its health.
    assert beats[on].due_at < utc_now() + timedelta(hours=6)
    assert beats[on].last_success is True


async def test_enabled_again_and_missed_again_it_is_told(
    db: AsyncSession, client: AsyncClient, wire: Wire
) -> None:
    """Told down, disabled while the job is rebuilt, enabled: unknown, then its job
    never calls. The page goes from unknown to down; is anybody told?"""
    await watch_all(db)
    check_id, token = await make_heartbeat(db)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    assert await minute_pass(db) == [check_id]
    await deliver_in(db)
    assert wire.told() == ["down"]
    await _set_enabled(db, check_id, enabled=False)
    # The job works again meanwhile: the call is taken, no result is stored.
    assert await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    await _set_enabled(db, check_id, enabled=True)
    who = await bearer(db, "viewer")
    beat = api_body(await client.get(f"{ADMIN}/heartbeats/{check_id}", headers=who))
    assert beat["latest_status"] == "unknown"

    assert await minute_pass(db, utc_now() + timedelta(hours=26)) == [check_id]
    await deliver_in(db)
    assert wire.told() == ["down", "down"]


async def test_control_an_ordinary_check_disabled_in_an_outage(
    db: AsyncSession, wire: Wire
) -> None:
    """How a check an agent runs is told of in the same steps."""
    scene = await make_scene(db)
    now = utc_now()
    await scene.report(scene.agents[0], now - timedelta(minutes=30), False)
    check_id = scene.check.id
    for enabled in (False, True):
        await _set_enabled(db, check_id, enabled=enabled)
    await db.refresh(scene.check)
    await db.refresh(scene.agents[0])
    await scene.report(scene.agents[0], now, False)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("period", [HOUR, DAY])
async def test_the_resend_interval_says_how_often_an_outage_is_told(
    db: AsyncSession, wire: Wire, period: int
) -> None:
    """The guide: "The alert's resend interval says how often an outage is told again
    while it lasts." Every hour; the hourly job is the control."""
    await watch_all(db, resend_interval_minutes=60)
    check_id, _ = await make_heartbeat(db, period_seconds=period)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    start = utc_now()
    assert await minute_pass(db, start) == [check_id]
    await deliver_in(db)
    for hour in range(1, 6):
        await _age_log(db, timedelta(minutes=62))
        await minute_pass(db, start + timedelta(minutes=62 * hour))
        await deliver_in(db)
    assert len(wire.told()) == 6


@pytest.mark.parametrize("period", [HOUR, DAY])
async def test_an_outage_snoozed_as_it_began_is_told_once_the_snooze_ends(
    db: AsyncSession, wire: Wire, period: int
) -> None:
    """Snoozed for 15 minutes across the missed call. The hourly job is the control."""
    await watch_all(db)
    alert_id = await db.scalar(select(Alert.id))
    assert alert_id is not None
    check_id, _ = await make_heartbeat(db, period_seconds=period)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    await AlertCoreService.snooze_alert_check(db, alert_id, check_id, 15)
    start = utc_now()
    assert await minute_pass(db, start) == [check_id]
    await deliver_in(db)
    assert wire.told() == []
    await AlertCoreService.unsnooze_alert_check(db, alert_id, check_id)
    db.expire_all()
    await minute_pass(db, start + timedelta(hours=2))
    await deliver_in(db)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("days", [1, 7])
async def test_what_happened_dates_an_outage_from_its_first_missed_call(
    db: AsyncSession, client: AsyncClient, wire: Wire, days: int
) -> None:
    """Three calls missed, the first told of; a daily job is the control."""
    await watch_all(db)
    check_id, _ = await make_heartbeat(db, period_seconds=days * DAY)
    first = timedelta(days=2 * days, hours=1)
    await stored_result(db, check_id, first + timedelta(days=days))
    await decide_in(db)
    await stored_result(db, check_id, first, error="No call")
    await deliver_in(db)
    assert wire.told() == ["down"]
    await _age_log(db, first)
    for ago in (timedelta(days=days, hours=1), timedelta(hours=1)):
        await stored_result(db, check_id, ago, error="No call")
        await deliver_in(db)
    assert wire.told() == ["down"]
    found = api_body(
        await client.get(
            f"{ADMIN}/checks/outages",
            params={"hours": 24},
            headers=await bearer(db, "viewer"),
        )
    )
    outage = found["outages"][0]
    assert outage["check_id"] == str(check_id)
    began = datetime.fromisoformat(outage["started_at"])
    assert (outage["told"], began < utc_now() - first + timedelta(hours=1)) == (
        True,
        True,
    ), outage


@pytest.mark.parametrize("days", [7, 31])
async def test_fleet_health_says_when_a_monthly_one_last_succeeded(
    db: AsyncSession, client: AsyncClient, days: int
) -> None:
    """One call missed; a weekly job is the control."""
    check_id, _ = await make_heartbeat(db, period_seconds=days * DAY)
    await stored_result(db, check_id, timedelta(days=days, hours=2))
    await stored_result(db, check_id, timedelta(hours=1), error="No call")
    health = api_body(
        await client.get(
            f"{ADMIN}/checks/fleet-health", headers=await bearer(db, "viewer")
        )
    )
    assert health["down"][0]["last_success_at"] is not None, health["down"]


async def test_the_mcp_tools_take_a_heartbeat(db: AsyncSession, wire: Wire) -> None:
    await watch_all(db)
    alert = await db.scalar(select(Alert))
    provider = await db.scalar(select(NotificationProvider))
    assert alert is not None and provider is not None
    check_id, token = await make_heartbeat(db, tags=["t"])
    for failed in (False, True):
        await HeartbeatCoreService.record_call(db, token, job_call(failed=failed))
        await deliver_in(db)
    one = {"check_id": str(check_id)}
    calls: list[tuple[str, dict[str, Any]]] = [
        ("list_checks", {}),
        ("list_checks", {"status": "down"}),
        ("list_checks", {"check_type": "heartbeat"}),
        ("count_checks", {}),
        ("get_check", one),
        ("get_check_results", one),
        ("get_check_history", one),
        ("get_check_summary", one),
        ("list_check_dependents", one),
        ("explain_alerts", one),
        ("fleet_health", {}),
        ("what_happened", {}),
        ("list_notification_logs", one),
        ("list_heartbeats", {"status": "down", "tag": "t"}),
        ("get_heartbeat", one),
    ]
    writes: list[tuple[str, dict[str, Any]]] = [
        ("enable_check", one),
        ("disable_check", one),
        ("update_check", one | {"changes": {"enabled": False}}),
        ("clone_check", one | {"display_name": "c"}),
        ("set_check_dependents", one | {"check_ids": []}),
        ("bulk_disable_checks", {"check_ids": [str(check_id)]}),
        ("bulk_enable_checks", {"check_ids": [str(check_id)]}),
        ("bulk_update_checks", {"check_ids": [str(check_id)], "changes": {}}),
        ("update_heartbeat", one | {"changes": {"enabled": True, "grace_seconds": 60}}),
        ("snooze_alert_check", one | {"alert_id": str(alert.id), "minutes": 5}),
        ("replace_heartbeat_address", one),
        ("delete_check", one),
        ("delete_heartbeat", one),
    ]
    said: dict[str, Any] = {}
    leaked = []
    async with mcp_http() as http:
        _, viewer = await user_with_token(db, "viewer", ["*"])
        for tool, arguments in calls:
            failed, answer = await McpCaller(http, viewer).call(tool, **arguments)
            said[f"{tool} {sorted(arguments)}"] = (failed, answer[:600])
            if token in answer:
                leaked.append(tool)
        _, editor = await user_with_token(db, "editor", ["*"])
        for tool, arguments in writes:
            failed, answer = await McpCaller(http, editor).call(tool, **arguments)
            said[f"{tool} write"] = (failed, answer[:400])
    assert not leaked
    broke = {k: v for k, v in said.items() if v[0] and "internal" in str(v[1]).lower()}
    assert not broke, broke


async def test_an_agent_registering_under_the_built_in_name_is_answered(
    db: AsyncSession, client: AsyncClient
) -> None:
    await make_heartbeat(db)
    _, key = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="office"), created_by="tests"
    )
    answers = []
    for name in ("attic", "LuxSwirl server"):
        resp = await client.post(
            "/api/v1/agent/register",
            json={"agent_name": name, "agent_run_id": uuid4().hex, "hostname": "h"},
            headers={"Authorization": f"Bearer {key}"},
        )
        answers.append((resp.status_code, resp.text))
    assert answers[0][0] < 300, answers
    assert answers[1][0] < 500, answers


async def test_a_changed_period_while_up_is_not_blamed_early(
    db: AsyncSession,
) -> None:
    """The control of the first test: one never disabled, called an hour ago."""
    check_id, _ = await make_heartbeat(db)
    await set_calls(db, check_id, due=timedelta(hours=24), called=-timedelta(hours=1))
    await HeartbeatCoreService.update(db, check_id, HeartbeatUpdate(grace_seconds=600))
    assert await minute_pass(db, utc_now() + timedelta(hours=3)) == []


@pytest.mark.parametrize("change", ["none", "rename", "enable"])
async def test_prometheus_says_what_the_page_says(
    db: AsyncSession, client: AsyncClient, change: str
) -> None:
    """A heartbeat that is down, renamed or enabled again: a rule on
    `luxswirl_check_success == 0` reads the gauge. Unchanged is the control."""
    check_id, token = await make_heartbeat(db, display_name="before")
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    if change == "rename":
        await HeartbeatCoreService.update(
            db, check_id, HeartbeatUpdate(display_name="after")
        )
    elif change == "enable":
        for enabled in (False, True):
            await _set_enabled(db, check_id, enabled=enabled)
    await MetricsCollectorCoreService.refresh_agent_status(db)
    beat = api_body(
        await client.get(
            f"{ADMIN}/heartbeats/{check_id}", headers=await bearer(db, "viewer")
        )
    )
    shown = [
        sample.value
        for metric in check_success.collect()
        for sample in metric.samples
        if sample.labels["check"].endswith(("before", "after"))
    ]
    expected = {"down": [0.0], "unknown": []}[beat["latest_status"]]
    assert shown == expected, beat


async def test_the_dashboard_counts_and_filters_agree(db: AsyncSession) -> None:
    down, token = await make_heartbeat(db, display_name="down")
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    up, token = await make_heartbeat(db, display_name="up")
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    waiting, _ = await make_heartbeat(db, display_name="waiting")
    off, token = await make_heartbeat(db, display_name="off")
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await _set_enabled(db, off, enabled=False)
    found = {
        status: set(await CheckResultCoreService.filtered_check_ids(db, status=status))
        for status in ("up", "down", "unknown")
    }
    assert found == {"up": {up}, "down": {down}, "unknown": {waiting, off}}
