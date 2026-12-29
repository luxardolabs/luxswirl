"""An install that chose to leave something out is in order: a check its down alert leaves
out by tag is no finding, and an editor accepts "there is no alert for this", which comes
back once what it says gets worse. None of it has the outside address called."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.notification_provider_model import NotificationProvider
from app.services.core.alive_call_core_service import AliveCallCoreService
from fixtures.check_runs import api
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.heartbeats import bearer
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.platform import make_platform, minutes_ago
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ALERTING = "/api/v1/admin/alerting"
ACCEPTED = f"{ALERTING}/accepted"
UNCOVERED = "uncovered_checks"
SILENT = "missing_no_data"


class Install:
    """One agent, one provider that works, and a down alert that leaves `dev` out."""

    def __init__(
        self,
        db: AsyncSession,
        agent: Agent,
        provider: NotificationProvider,
        down: Alert,
    ) -> None:
        self.db = db
        self.agent = agent
        self.provider = provider
        self.down = down

    async def check(self, name: str, *tags: str, **over: Any) -> Check:
        check = make_check(
            agent_id=self.agent.id, display_name=name, tags=list(tags), **over
        )
        self.db.add(check)
        await self.db.flush()
        return check

    async def alert(self, trigger: str, **over: Any) -> Alert:
        alert = make_alert(
            **{"trigger_type": trigger, "is_global": True, "name": trigger, **over}
        )
        self.db.add(alert)
        await self.db.flush()
        self.db.add(
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=self.provider.id
            )
        )
        await self.db.flush()
        return alert


@pytest.fixture
async def install(db: AsyncSession) -> Install:
    agent = make_agent(last_seen=utc_now())
    provider = make_notification_provider(last_test_at=minutes_ago(1))
    db.add_all([agent, provider])
    await db.flush()
    made = Install(db, agent, provider, make_alert())
    made.down = await made.alert(
        "status_change",
        trigger_config={
            "on_status": ["error"],
            "check_filters": {"exclude_tags": ["dev"]},
        },
    )
    for kind in ("agent_offline", "ssl_cert_expiry", "platform_health"):
        await made.alert(
            kind,
            is_global=kind != "platform_health",
            trigger_config=(
                {"days_thresholds": [30]} if kind == "ssl_cert_expiry" else {}
            ),
        )
    await made.check("shop")
    return made


async def _editor(db: AsyncSession, scopes: list[str] | None = None) -> dict[str, str]:
    return await bearer(db, "editor", *(scopes or ()))


async def _health(http: AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    answer = await http.get(ALERTING, headers=headers)
    assert answer.status_code == 200, answer.text
    return dict(api_body(answer))


async def _accept(
    http: AsyncClient, headers: dict[str, str], finding: str, **body: Any
) -> dict[str, Any]:
    answer = await http.put(f"{ACCEPTED}/{finding}", headers=headers, json=body)
    assert answer.status_code == 200, answer.text
    return dict(api_body(answer))


# ── Left out by the alert's own tag ──────────────────────────────────────────


async def test_a_check_left_out_by_tag_is_told_apart_from_one_nothing_covers(
    db: AsyncSession, install: Install
) -> None:
    left = await install.check("dev site", "dev")
    await install.alert("no_data")
    async with api() as http:
        health = await _health(http, await _editor(db))
    assert health["in_order"], health["needs_a_look"]
    assert health["uncovered_count"] == 0
    assert health["left_out_count"] == 1
    assert [each["check_id"] for each in health["left_out"]] == [str(left.id)]


async def test_only_the_tag_of_an_alert_that_would_tell_leaves_out_on_purpose(
    db: AsyncSession, install: Install
) -> None:
    """An alert that is off, tells nobody, or would not reach the check anyway leaves
    nothing out."""
    other = make_agent(agent_name="elsewhere", last_seen=utc_now())
    db.add(other)
    await db.flush()
    tagged = {"check_filters": {"exclude_tags": ["lab"]}}
    await install.alert("status_change", is_enabled=False, trigger_config=tagged)
    await install.alert(
        "status_change",
        trigger_config={
            "check_filters": {"exclude_tags": ["lab"], "agent_ids": [str(other.id)]}
        },
    )
    db.add(make_alert(is_global=True, trigger_config=tagged))
    install.down.trigger_config = {
        "on_status": ["error"],
        "check_filters": {"check_names": ["shop"], "exclude_tags": ["dev"]},
    }
    await install.check("bench", "lab", "dev")
    async with api() as http:
        health = await _health(http, await _editor(db))
    assert (health["uncovered_count"], health["left_out_count"]) == (1, 0)
    assert not health["in_order"]


async def test_an_alert_that_leaves_every_check_out_is_no_order(
    db: AsyncSession, install: Install
) -> None:
    """Nobody would be told of any outage: that is a finding, which a person may accept,
    and no choice read from a tag."""
    (shop,) = await install.db.run_sync(lambda session: session.query(Check).all())
    shop.tags = ["dev"]
    await install.alert("no_data")
    await db.flush()
    async with api() as http:
        health = await _health(http, await _editor(db))
    assert (health["uncovered_count"], health["left_out_count"]) == (1, 0)
    assert not health["in_order"]


# ── Accepted ─────────────────────────────────────────────────────────────────


async def test_a_missing_alert_is_accepted_shown_and_taken_back(
    db: AsyncSession, install: Install
) -> None:
    headers = await _editor(db)
    async with api() as http:
        before = await _health(http, headers)
        accepted = await _accept(http, headers, SILENT)
        after = await _health(http, headers)
        back = await http.delete(f"{ACCEPTED}/{SILENT}", headers=headers)
        again = await _health(http, headers)
        gone = await http.delete(f"{ACCEPTED}/{SILENT}", headers=headers)
    assert before["needs_a_look"] == ["There is no alert for: check silent"]
    assert [each["finding"] for each in before["can_be_accepted"]] == [SILENT]
    assert after["in_order"], after["needs_a_look"]
    # What v1 published still says it.
    assert after["missing_alerts"] == ["no_data"]
    assert after["accepted"] == [accepted]
    assert after["can_be_accepted"] == []
    assert accepted["accepted_by"]
    assert accepted["accepted_at"]
    assert accepted["says"] == "There is no alert for: check silent"
    assert back.status_code == 204
    assert not again["in_order"]
    assert again["accepted"] == []
    assert gone.status_code == 404


async def test_accepted_checks_come_back_with_one_more(
    db: AsyncSession, install: Install
) -> None:
    install.down.trigger_config = {"check_filters": {"check_names": ["shop"]}}
    await install.alert("no_data")
    first = await install.check("one")
    await install.check("two")
    headers = await _editor(db)
    async with api() as http:
        uncounted = await http.put(f"{ACCEPTED}/{UNCOVERED}", headers=headers, json={})
        stale = await http.put(
            f"{ACCEPTED}/{UNCOVERED}", headers=headers, json={"expected_count": 1}
        )
        await _accept(http, headers, UNCOVERED, expected_count=2)
        accepted = await _health(http, headers)
        await db.delete(first)
        fewer = await _health(http, headers)
        await install.check("three")
        worse = await _health(http, headers)
    assert uncounted.status_code == 422
    assert stale.status_code == 409
    assert accepted["in_order"], accepted["needs_a_look"]
    assert accepted["uncovered_count"] == 2
    assert fewer["in_order"]
    assert worse["needs_a_look"] == [
        "2 checks are covered by no alert that would tell of an outage, 1 of them "
        "since that was accepted"
    ]
    assert worse["accepted"] == []
    assert [each["checks"] for each in worse["can_be_accepted"]] == [2]


async def test_what_got_better_in_between_is_not_accepted_again(
    db: AsyncSession, install: Install
) -> None:
    """The watch's pass forgets what is no longer so: an alert made and deleted, a check
    covered and then not. One that was only paused stays accepted."""
    install.down.trigger_config = {"check_filters": {"check_names": ["shop"]}}
    paused, covered = await install.check("paused"), await install.check("covered")
    headers = await _editor(db)
    platform = await make_platform(db, agent_name="watcher")
    async with api() as http:
        await _accept(http, headers, SILENT)
        await _accept(http, headers, UNCOVERED, expected_count=2)
        paused.enabled = False
        silent = await install.alert("no_data")
        install.down.trigger_config = {
            "check_filters": {"check_names": ["shop", "covered"]}
        }
        await platform.watch(1)
        paused.enabled = True
        await db.flush()
        kept = await _health(http, headers)
        silent.soft_delete()
        install.down.trigger_config = {"check_filters": {"check_names": ["shop"]}}
        await db.flush()
        await platform.watch(1)
        worse = await _health(http, headers)
    assert covered.id != paused.id
    assert kept["in_order"], kept["needs_a_look"]
    assert [each["finding"] for each in kept["accepted"]] == [UNCOVERED]
    assert worse["accepted"] == []
    assert len(worse["needs_a_look"]) == 2


@pytest.mark.parametrize("finding", [SILENT, "missing_platform_health"])
async def test_an_alert_made_and_deleted_at_once_is_missing_again(
    db: AsyncSession, install: Install, finding: str
) -> None:
    """Between two passes of the watch, which sees neither."""
    platform = finding != SILENT
    if platform:
        kept = await db.scalars(
            select(Alert).where(Alert.trigger_type == "platform_health")
        )
        kept.one().soft_delete()
        await db.flush()
    headers = await _editor(db)
    path = "/api/v1/admin/platform-alerts" if platform else "/api/v1/admin/alerts"
    body = (
        {}
        if platform
        else {"trigger_type": "no_data", "trigger_config": {}, "is_global": True}
    )
    async with api() as http:
        await _accept(http, headers, finding)
        made = await http.post(path, headers=headers, json={"name": "brief", **body})
        assert made.status_code == 201, made.text
        gone = await http.delete(f"{path}/{api_body(made)['id']}", headers=headers)
        assert gone.status_code == 204
        health = await _health(http, headers)
    assert finding in [each["finding"] for each in health["can_be_accepted"]]


async def test_a_brief_down_alert_ends_the_acceptance_of_uncovered_checks(
    db: AsyncSession, install: Install
) -> None:
    await install.check("loose")
    install.down.trigger_config = {"check_filters": {"check_names": ["shop"]}}
    await db.flush()
    headers = await _editor(db)
    alerts = "/api/v1/admin/alerts"
    async with api() as http:
        await _accept(http, headers, UNCOVERED, expected_count=1)
        made = await http.post(
            alerts,
            headers=headers,
            json={
                "name": "brief",
                "trigger_type": "status_change",
                "trigger_config": {"on_status": ["error"]},
                "is_global": True,
                "notification_provider_ids": [str(install.provider.id)],
            },
        )
        assert made.status_code == 201, made.text
        await http.delete(f"{alerts}/{api_body(made)['id']}", headers=headers)
        health = await _health(http, headers)
    assert UNCOVERED in [each["finding"] for each in health["can_be_accepted"]]


async def test_what_is_broken_cannot_be_accepted(
    db: AsyncSession, install: Install
) -> None:
    install.provider.last_test_error = "HTTP 401"
    await db.flush()
    headers = await _editor(db)
    async with api() as http:
        health = await _health(http, headers)
        unknown = await http.put(
            f"{ACCEPTED}/provider_failing", headers=headers, json={}
        )
        no_finding = await http.put(
            f"{ACCEPTED}/missing_check_down", headers=headers, json={}
        )
        await _accept(http, headers, SILENT)
        after = await _health(http, headers)
    assert [each["finding"] for each in health["can_be_accepted"]] == [SILENT]
    assert unknown.status_code == 422
    assert no_finding.status_code == 404
    assert not after["in_order"]
    assert any("HTTP 401" in need for need in after["needs_a_look"])


async def test_accepting_that_nobody_is_told_calls_nobody_outside(
    db: AsyncSession, install: Install
) -> None:
    install.down.soft_delete()
    await install.alert("no_data")
    await db.flush()
    headers = await _editor(db)
    untold = "no alert that is on tells of an outage through a provider that works"
    async with api() as http:
        await _accept(http, headers, "missing_check_down")
        await _accept(http, headers, UNCOVERED, expected_count=1)
        health = await _health(http, headers)
    assert health["in_order"], health["needs_a_look"]
    assert untold in await AliveCallCoreService.why_not(db, utc_now())


async def test_the_starter_alerts_leave_an_accepted_one_out_unless_it_is_named(
    db: AsyncSession, install: Install
) -> None:
    headers = await _editor(db)
    body = {"notification_provider_ids": [str(install.provider.id)]}
    async with api() as http:
        await _accept(http, headers, SILENT)
        rest = await http.post(f"{ALERTING}/starter-alerts", headers=headers, json=body)
        async with web_client_as(db, "editor") as web:
            form = await web.get("/alerting/starter-alerts")
        named = await http.post(
            f"{ALERTING}/starter-alerts",
            headers=headers,
            json={**body, "alerts": ["no_data"]},
        )
        health = await _health(http, headers)
    assert api_body(rest)["made"] == []
    assert "Accepted" in form.text
    assert "checked" not in form.text.split('value="no_data"')[1].split(">")[0]
    assert len(api_body(named)["made"]) == 1
    assert health["accepted"] == []


# ── Who may ──────────────────────────────────────────────────────────────────


async def test_accepting_is_an_editors(db: AsyncSession, install: Install) -> None:
    viewer = await bearer(db, "viewer")
    reads = await _editor(db, ["alerts:read", "checks:read"])
    no_checks = await _editor(db, ["alerts:write"])
    path = f"{ACCEPTED}/{SILENT}"
    async with api() as http:
        for headers in (viewer, reads, no_checks):
            refused = await http.put(path, headers=headers, json={})
            assert refused.status_code == 403, refused.text
        for headers in (viewer, reads):
            assert (await http.delete(path, headers=headers)).status_code == 403
    async with web_client_as(db, "viewer") as web:
        page = await web.get("/alerting")
        posted = await web.post(f"/alerting/accepted/{SILENT}")
    assert "/alerting/accepted/" not in page.text
    assert posted.status_code != 200


async def test_the_page_offers_shows_and_takes_back(
    db: AsyncSession, install: Install
) -> None:
    await install.check("dev site", "dev")
    path = f"/alerting/accepted/{SILENT}"
    async with web_client_as(db, "editor") as web:
        before = (await web.get("/alerting")).text
        accepted = await web.post(path)
        after = (await web.get("/alerting")).text
        back = await web.delete(path)
        again = (await web.get("/alerting")).text
    assert f'data-ajax-url="{path}"' in before
    assert accepted.status_code == back.status_code == 200
    assert "In order" in after
    assert "1 check is left out on purpose" in after
    assert "Take back" in after
    assert "Accepted by" in after
    assert "Every enabled check has an alert" not in after
    assert "1 thing needs a look" in again


async def test_an_assistant_accepts_and_takes_back(
    db: AsyncSession, install: Install
) -> None:
    await install.check("loose")
    install.down.trigger_config = {"check_filters": {"check_names": ["shop"]}}
    await db.flush()
    _, token = await user_with_token(db, "editor", ["*"])
    async with mcp_http() as http:
        editor = McpCaller(http, token)
        health = await editor.ok("alerting_health")
        for each in health["can_be_accepted"]:
            told = {"expected_count": each["checks"]} if each["checks"] else {}
            await editor.ok("accept_alerting_finding", finding=each["finding"], **told)
        order = await editor.ok("alerting_health")
        await editor.call("take_back_alerting_finding", finding=SILENT)
        again = await editor.ok("alerting_health")
        wrong = await editor.refused("accept_alerting_finding", finding="job_failing")
    assert order["in_order"], order["needs_a_look"]
    assert {each["finding"] for each in order["accepted"]} == {UNCOVERED, SILENT}
    assert not again["in_order"]
    assert "finding" in wrong
    assert UUID(health["uncovered"][0]["check_id"])
