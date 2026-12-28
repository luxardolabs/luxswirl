"""Would anybody be told: the page, the admin API and MCP give one answer, each role
reads and changes what is its own, and v1's alert routes go on as published."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.exceptions import NotFoundException
from app.models.alert_model import Alert
from app.models.enum_model import (
    NotificationStatus,
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
    StarterAlert,
    UserRole,
)
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.models.platform_problem_model import PlatformProblem
from app.models.scheduler_model import JobConfiguration
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.insight_core_service import InsightCoreService
from fixtures.check_runs import api
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.heartbeats import bearer
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.platform import make_platform, minutes_ago, platform_alert
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ADMIN = "/api/v1/admin"
ALERTING = f"{ADMIN}/alerting"
PLATFORM = f"{ADMIN}/platform-alerts"


async def _provider(db: AsyncSession, **over: Any) -> NotificationProvider:
    provider = make_notification_provider(**over)
    db.add(provider)
    await db.flush()
    return provider


async def _failed(db: AsyncSession, alert: Alert, provider: Any) -> None:
    db.add(
        NotificationLog(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            status=NotificationStatus.FAILED,
            attempts=5,
            error_message="HTTP 401 Unauthorized",
            sent_at=minutes_ago(60),
            delivered_at=minutes_ago(60),
        )
    )
    await db.flush()


# ── What it says ─────────────────────────────────────────────────────────────


async def test_an_install_with_nothing_is_told_what_it_lacks(db: AsyncSession) -> None:
    db.add(make_agent(last_seen=minutes_ago(0)))
    health = await AlertingHealthCoreService.read(db, UserRole.VIEWER)
    assert not health.in_order
    assert health.missing_alerts == list(StarterAlert)
    assert "No notification provider is on" in health.needs_a_look[0]
    assert health.needs_a_look[-1].endswith("LuxSwirl itself"), health.needs_a_look[-1]


async def test_a_provider_that_fails_is_no_health_and_would_tell_nobody(
    db: AsyncSession,
) -> None:
    agent = make_agent(last_seen=minutes_ago(0))
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    alert = make_alert(is_global=True)
    provider = await _provider(db, friendly_name="Email")
    db.add_all([check, alert])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
    )
    await db.flush()
    before = await InsightCoreService.explain_alerts(db, UserRole.ADMIN, check.id)
    assert before.would_tell

    await _failed(db, alert, provider)
    fleet = await InsightCoreService.fleet_health(db)
    explained = await InsightCoreService.explain_alerts(db, UserRole.ADMIN, check.id)
    health = await AlertingHealthCoreService.read(db, UserRole.VIEWER)

    said = "Its last send failed: HTTP 401 Unauthorized"
    assert not fleet.healthy
    assert [each.detail for each in fleet.platform_problems] == [said]
    assert not explained.would_tell
    assert explained.alerts[0].providers[0].held_by == said
    assert f"Email: {said}" in health.needs_a_look
    # A token that may not read of providers learns that one fails, not which or why.
    short = await InsightCoreService.fleet_health(db, reads_notifications=False)
    assert "Email" not in short.model_dump_json()
    # The status with its words: an id in the answer can hold the digits.
    assert "HTTP 401" not in short.model_dump_json()
    assert "Unauthorized" not in short.model_dump_json()
    assert not short.healthy


async def test_a_fleet_with_nothing_down_is_not_healthy_while_a_job_fails(
    db: AsyncSession,
) -> None:
    db.add(make_agent(last_seen=minutes_ago(0), version=settings.app_version))
    await db.flush()
    assert (await InsightCoreService.fleet_health(db)).healthy
    db.add(
        JobConfiguration(
            job_key="cleanup",
            function_name="cleanup",
            display_name="Cleanup",
            category=SchedulerJobCategory.CLEANUP,
            trigger_type=SchedulerTriggerType.INTERVAL,
            interval_seconds=60,
            enabled=True,
            retry_limit=0,
            retry_count=3,
            last_status=SchedulerExecutionStatus.FAILED,
        )
    )
    await db.flush()
    fleet = await InsightCoreService.fleet_health(db)
    assert not fleet.healthy
    assert [each.subject for each in fleet.platform_problems] == [
        "Scheduler job Cleanup"
    ]


async def test_which_checks_no_alert_covers(db: AsyncSession) -> None:
    agent = make_agent(last_seen=minutes_ago(0))
    db.add(agent)
    await db.flush()
    names = ("told", "off", "slow alone", "through nobody", "disabled")
    checks = {
        name: make_check(
            agent_id=agent.id, display_name=name, enabled=name != "disabled"
        )
        for name in names
    }
    provider = await _provider(db)
    down = make_alert(is_global=False)
    slow = make_alert(
        is_global=True, trigger_type="threshold", trigger_config={"value": 10}
    )
    silent = make_alert(is_global=False, name="to nobody")
    db.add_all([*checks.values(), down, slow, silent])
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=down.id, check_id=checks["told"].id),
            make_alert_check_mapping(
                alert_id=down.id, check_id=checks["off"].id, is_enabled=False
            ),
            make_alert_check_mapping(
                alert_id=silent.id, check_id=checks["through nobody"].id
            ),
            *(
                make_alert_notification_mapping(
                    alert_id=alert.id, notification_provider_id=provider.id
                )
                for alert in (down, slow)
            ),
        ]
    )
    await db.flush()
    health = await AlertingHealthCoreService.read(db, UserRole.VIEWER)
    assert [each.check_name for each in health.uncovered] == [
        "off",
        "slow alone",
        "through nobody",
    ]
    assert health.uncovered_count == 3
    assert [each.alert_name for each in health.alerts_without_provider] == ["to nobody"]


# ── The alerts to start with ─────────────────────────────────────────────────


async def test_starter_alerts_are_made_once_and_leave_all_in_order(
    db: AsyncSession,
) -> None:
    agent = make_agent(last_seen=minutes_ago(0))
    db.add(agent)
    await db.flush()
    db.add(make_check(agent_id=agent.id))
    provider = await _provider(db, last_test_at=minutes_ago(1))
    body = {"notification_provider_ids": [str(provider.id)]}
    async with api() as client:
        editor = await bearer(db, "editor")
        viewer = await bearer(db, "viewer")
        refused = await client.post(
            f"{ALERTING}/starter-alerts", json=body, headers=viewer
        )
        made = await client.post(
            f"{ALERTING}/starter-alerts", json=body, headers=editor
        )
        again = await client.post(
            f"{ALERTING}/starter-alerts", json=body, headers=editor
        )
        health = await client.get(ALERTING, headers=viewer)

    assert refused.status_code == 403
    assert made.status_code == 201, made.text
    assert len(api_body(made)["made"]) == len(StarterAlert)
    assert api_body(again) == {"made": [], "had": [kind.value for kind in StarterAlert]}
    assert api_body(health)["in_order"], api_body(health)["needs_a_look"]
    assert len((await db.scalars(select(Alert))).all()) == len(StarterAlert)


async def test_an_install_with_alerts_is_offered_what_it_lacks(
    db: AsyncSession,
) -> None:
    provider = await _provider(db)
    db.add(make_alert(trigger_type="repeated_failure", is_enabled=False))
    await db.flush()
    async with web_client_as(db, "editor") as web:
        page = (await web.get("/alerting/starter-alerts")).text
        saved = await web.post(
            "/alerting/starter-alerts",
            data={"alerts": ["agent_offline"], "provider_ids": [str(provider.id)]},
        )
        nothing = await web.post(
            "/alerting/starter-alerts", data={"provider_ids": [str(provider.id)]}
        )
    assert "Check down" not in page
    assert "Agent offline" in page
    assert (saved.status_code, nothing.status_code) == (200, 422)
    triggers = (await db.scalars(select(Alert.trigger_type))).all()
    assert sorted(str(each) for each in triggers) == [
        "agent_offline",
        "repeated_failure",
    ]


async def test_the_first_provider_brings_the_alerts_ticked_with_it(
    db: AsyncSession,
) -> None:
    form = {
        "provider_type": "webhook",
        "friendly_name": "Hook",
        "config_post_url": "https://example.test/hook",
        "is_enabled": "true",
    }
    async with web_client_as(db, "editor") as web:
        url = "/notification-providers/create-form?provider_type=webhook"
        first = (await web.get(url)).text
        plain = await web.post("/notification-providers/create", data=form)
        none_made = (await db.scalars(select(Alert))).all()
        with_two = await web.post(
            "/notification-providers/create",
            data={**form, "starter_alerts": ["check_down", "platform_health"]},
        )
        later = (await web.get(url)).text
    assert first.count('name="starter_alerts"') == len(StarterAlert)
    assert first.count("checked") > later.count("checked")
    assert (plain.status_code, with_two.status_code) == (200, 200)
    # Never made unasked.
    assert none_made == []
    made = (await db.scalars(select(Alert).order_by(Alert.name))).all()
    assert [alert.name for alert in made] == ["Check down", "LuxSwirl itself"]
    assert later.count('name="starter_alerts"') == len(StarterAlert) - 2


# ── The alerts about LuxSwirl itself, apart from v1's ────────────────────────


async def test_platform_alerts_have_routes_of_their_own_and_v1_none_of_them(
    db: AsyncSession,
) -> None:
    provider = await _provider(db)
    async with api() as client:
        editor = await bearer(db, "editor")
        made = await client.post(
            PLATFORM,
            json={
                "name": "itself",
                "conditions": ["job_failing", "agent_backlog"],
                "notification_provider_ids": [str(provider.id)],
            },
            headers=editor,
        )
        assert made.status_code == 201, made.text
        alert = api_body(made)
        listed = await client.get(PLATFORM, headers=editor)
        v1 = await client.get(f"{ADMIN}/alerts", headers=editor)
        by_id = await client.get(f"{ADMIN}/alerts/{alert['id']}", headers=editor)
        changed_there = await client.patch(
            f"{ADMIN}/alerts/{alert['id']}", json={"name": "x"}, headers=editor
        )
        made_there = await client.post(
            f"{ADMIN}/alerts",
            json={
                "name": "x",
                "trigger_type": "platform_health",
                "trigger_config": {},
            },
            headers=editor,
        )
        changed = await client.patch(
            f"{PLATFORM}/{alert['id']}",
            json={"conditions": ["job_failing"], "is_enabled": False},
            headers=editor,
        )
        cleared = await client.patch(
            f"{PLATFORM}/{alert['id']}", json={"conditions": None}, headers=editor
        )
        gone = await client.delete(f"{PLATFORM}/{alert['id']}", headers=editor)
        after = await client.get(f"{PLATFORM}/{alert['id']}", headers=editor)

    assert alert["conditions"] == ["agent_backlog", "job_failing"]
    assert [each["id"] for each in api_body(listed)["items"]] == [alert["id"]]
    assert api_body(v1)["items"] == []
    assert [by_id.status_code, changed_there.status_code] == [404, 404]
    assert made_there.status_code == 422
    assert api_body(changed)["conditions"] == ["job_failing"]
    assert api_body(changed)["is_enabled"] is False
    assert cleared.status_code == 422
    assert [gone.status_code, after.status_code] == [204, 404]


async def test_a_platform_alert_never_covers_a_check(db: AsyncSession) -> None:
    alert, _ = await platform_alert(db)
    platform = await make_platform(db)
    check = make_check(agent_id=platform.agent.id)
    db.add(check)
    await db.flush()
    with pytest.raises(NotFoundException):
        await AlertCoreService.sync_check_alerts(db, check.id, [alert.id])


async def test_only_an_editor_snoozes_a_problem_that_goes_on(db: AsyncSession) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    for _ in range(2):
        await platform.watch(6, container_processes=950)
    problem = await platform.problem()
    url = f"{ALERTING}/problems/{problem.id}/snooze"
    async with api() as client:
        editor, viewer = await bearer(db, "editor"), await bearer(db, "viewer")
        refused = await client.post(url, json={}, headers=viewer)
        too_long = await client.post(url, json={"minutes": 1441}, headers=editor)
        done = await client.post(url, json={"minutes": 5}, headers=editor)
        again = await client.delete(url, headers=editor)
        unknown = await client.post(
            f"{ALERTING}/problems/{UUID(int=5)}/snooze", json={}, headers=editor
        )
    assert [refused.status_code, too_long.status_code] == [403, 422]
    assert api_body(done)["snoozed_until"] is not None
    assert api_body(again)["snoozed_until"] is None
    assert unknown.status_code == 404


# ── The page ─────────────────────────────────────────────────────────────────


async def test_the_page_offers_each_role_what_it_may_do(db: AsyncSession) -> None:
    platform = await make_platform(db, agent_name="<b>nas</b>")
    alert, (mail,) = await platform_alert(db, "mail.example.test")
    await _failed(db, alert, mail)
    await platform.watch()
    pages = {}
    for role in ("viewer", "editor", "admin"):
        async with web_client_as(db, role) as web:
            answer = await web.get("/alerting")
            assert answer.status_code == 200, answer.text[:300]
            pages[role] = answer.text
            opened = await web.get("/alerting/outside-watch")
            assert (opened.status_code == 200) is (role == "admin")
    for page in pages.values():
        assert "Its last send failed: HTTP 401 Unauthorized" in page
        assert "<b>nas</b>" not in page
    assert "Snooze a day" not in pages["viewer"]
    assert "Snooze a day" in pages["editor"]
    assert "Set one up" not in pages["editor"]
    assert "Set one up" in pages["admin"]
    # How large the database is, as the page that says more of it, is an admin's.
    assert "a database of" in pages["admin"]
    assert "a database of" not in pages["editor"] + pages["viewer"]
    async with api() as client:
        sizes = [
            api_body(await client.get(ALERTING, headers=await bearer(db, role)))[
                "database_size_bytes"
            ]
            for role in ("viewer", "editor", "admin")
        ]
    assert sizes[:2] == [None, None]
    assert sizes[2] > 0


async def test_the_form_makes_changes_and_deletes_a_platform_alert(
    db: AsyncSession,
) -> None:
    provider = await _provider(db)
    async with web_client_as(db, "editor") as web:
        form = (await web.get("/alerting/platform-alerts/new")).text
        nothing = await web.post("/alerting/platform-alerts", data={"name": "x"})
        made = await web.post(
            "/alerting/platform-alerts",
            data={
                "name": "itself",
                "conditions": ["job_failing"],
                "provider_ids": [str(provider.id)],
                "is_enabled": "true",
                "resend_interval_minutes": "",
            },
        )
        assert made.status_code == 200, made.text[:300]
        alert = (await db.scalars(select(Alert))).one()
        page = (await web.get("/alerting")).text
        edit = await web.get(f"/alerting/platform-alerts/{alert.id}/edit")
        gone = await web.delete(f"/alerting/platform-alerts/{alert.id}")
    assert form.count('name="conditions"') == 6
    assert nothing.status_code == 422
    assert alert.trigger_config == {"conditions": ["job_failing"]}
    assert (alert.notify_on_recovery, alert.resend_interval_minutes) == (False, None)
    assert "A scheduler job that fails" in page
    assert (edit.status_code, gone.status_code) == (200, 200)
    await db.refresh(alert)
    assert alert.is_deleted


async def test_what_happened_names_what_was_wrong_with_luxswirl(
    db: AsyncSession,
) -> None:
    db.add(
        PlatformProblem(
            kind="job_failing",
            subject_key="cleanup",
            subject_name="Scheduler job Cleanup",
            detail="Failed 3 times in a row",
            began_at=minutes_ago(90),
            opened_at=minutes_ago(90),
            ended_at=minutes_ago(30),
        )
    )
    await db.flush()
    happened = await InsightCoreService.what_happened(db, UserRole.VIEWER, 2, limit=5)
    assert [each.subject for each in happened.platform_problems] == [
        "Scheduler job Cleanup"
    ]
    earlier = await InsightCoreService.fleet_health(db)
    assert earlier.platform_problems == []


async def test_the_log_names_what_a_platform_notification_is_about(
    db: AsyncSession,
) -> None:
    """One recorded without a message too (an end nobody is told of)."""
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, "mail.example.test", notify_on_recovery=False)
    for _ in range(2):
        await platform.watch(6, container_processes=950)
    for _ in range(3):
        await platform.watch(6, container_processes=5)
    async with web_client_as(db, "viewer") as web:
        page = (await web.get("/notification-logs")).text
    assert page.count("Agent nas") >= 2
    assert "Agent Agent" not in page
    happened = await InsightCoreService.what_happened(db, UserRole.VIEWER, 2, limit=5)
    said = [notice.headline for notice in happened.other_notices]
    assert any("PROBLEM: Agent nas: Holds 950" in each for each in said), said
    assert "Agent nas: the problem is over" in said


async def test_a_token_that_may_not_read_agents_learns_only_that_one_is_in_trouble(
    db: AsyncSession,
) -> None:
    db.add(
        PlatformProblem(
            kind="agent_near_limit",
            subject_key="k",
            subject_name="Agent nas",
            detail="Holds 99",
            began_at=minutes_ago(9),
            opened_at=minutes_ago(9),
        )
    )
    await db.flush()
    narrow = ["checks:read", "notifications:read"]
    seen = []
    async with api() as client:
        for scopes in (["*:read"], narrow):
            answer = await client.get(
                f"{ADMIN}/checks/outages", headers=await bearer(db, "viewer", *scopes)
            )
            seen.append(answer.text)
    async with mcp_http() as http:
        for scopes in (["*:read"], narrow):
            _, token = await user_with_token(db, "viewer", scopes)
            seen.append(str(await McpCaller(http, token).ok("what_happened")))
    assert ["Agent nas" in text for text in seen] == [True, False, True, False]
    assert ["Holds 99" in text for text in seen] == [True, False, True, False]
    assert "An agent" in seen[1]


async def test_a_snooze_names_only_what_the_token_may_read(db: AsyncSession) -> None:
    problems = [
        PlatformProblem(
            kind=kind,
            subject_key=kind,
            subject_name=name,
            detail=detail,
            began_at=minutes_ago(9),
            opened_at=minutes_ago(9),
        )
        for kind, name, detail in (
            ("agent_near_limit", "Agent nas", "Holds 99"),
            ("provider_failing", "night mail", "HTTP 401"),
        )
    ]
    db.add_all(problems)
    await db.flush()
    said: dict[str, str] = {}
    for scopes in (["*"], ["alerts:write"]):
        async with api() as client:
            headers = await bearer(db, "editor", *scopes)
            answers = [
                await client.request(
                    method,
                    f"{ADMIN}/alerting/problems/{problem.id}/snooze",
                    headers=headers,
                    json={} if method == "POST" else None,
                )
                for problem in problems
                for method in ("POST", "DELETE")
            ]
        assert {answer.status_code for answer in answers} == {200}
        said[f"api {scopes[0]}"] = str([answer.text for answer in answers])
        _, token = await user_with_token(db, "editor", scopes)
        async with mcp_http() as http:
            caller = McpCaller(http, token)
            said[f"mcp {scopes[0]}"] = str(
                [
                    await caller.ok(tool, problem_id=str(problem.id))
                    for problem in problems
                    for tool in ("snooze_platform_problem", "unsnooze_platform_problem")
                ]
            )
    named = {
        who: [
            each
            for each in ("Agent nas", "Holds 99", "night mail", "HTTP 401")
            if each in text
        ]
        for who, text in said.items()
    }
    everything = ["Agent nas", "Holds 99", "night mail", "HTTP 401"]
    assert named == {
        "api *": everything,
        "mcp *": everything,
        "api alerts:write": [],
        "mcp alerts:write": [],
    }
