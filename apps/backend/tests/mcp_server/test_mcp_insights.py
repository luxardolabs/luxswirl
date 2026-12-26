"""The tools that answer a question: what happened, how the fleet is, and whether an
outage of a check would be told."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import NotificationStatus
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_log,
    make_notification_provider,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET_PATH = "path-token"


async def _call(
    db: AsyncSession, tool: str, role: str = "viewer", **arguments: Any
) -> Any:
    token = (await make_mcp_token(db, role, ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


def _results(
    check_id: UUID, agent_id: UUID, now: datetime, shape: str, **failed: Any
) -> list[Any]:
    """One result a minute, the last one just now: `.` succeeded and `x` failed."""
    return [
        make_check_result(
            check_id=check_id,
            agent_id=agent_id,
            timestamp=now - timedelta(minutes=len(shape) - 1 - place),
            success=mark == ".",
            **({} if mark == "." else failed),
        )
        for place, mark in enumerate(shape)
    ]


async def _check(
    db: AsyncSession, shape: str, now: datetime, **fields: Any
) -> tuple[Agent, Check]:
    agent, check = await setup_agent_with_check(db, **fields)
    agent.version = settings.app_version
    db.add_all(_results(check.id, agent.id, now, shape, error="refused"))
    await db.flush()
    return agent, check


# ── What happened ──────────────────────────────────────────────────────────────


async def test_each_outage_is_told_with_its_times_and_state(db: AsyncSession) -> None:
    now = utc_now()
    await _check(db, "..xxx..x....xx", now, display_name="web")
    await _check(db, "......", now, display_name="quiet")

    said = await _call(db, "what_happened", hours=1)

    assert (said["outage_count"], said["checks_affected"]) == (3, 1)
    newest, blip, first = said["outages"]
    assert [o["state"] for o in (newest, blip, first)] == ["ongoing", "over", "over"]
    assert [o["failed_results"] for o in (newest, blip, first)] == [2, 1, 3]
    assert first["duration_seconds"] == 180
    assert newest["ended_at"] is None
    assert (first["check_name"], first["error"]) == ("web", "refused")
    assert said["counted_all"] is True


async def test_an_outage_older_than_the_window_says_so(db: AsyncSession) -> None:
    now = utc_now()
    await _check(db, "." + "x" * 80, now, display_name="old")
    await _check(db, "x" * 5 + ".", now, display_name="new check")

    outages = {
        o["check_name"]: o
        for o in (await _call(db, "what_happened", hours=1))["outages"]
    }

    assert outages["old"]["began_earlier"] is True
    assert outages["new check"]["began_earlier"] is False


async def test_a_check_that_stopped_reporting_is_unknown_not_ongoing(
    db: AsyncSession,
) -> None:
    await _check(db, ".xx", utc_now() - timedelta(minutes=30))

    (outage,) = (await _call(db, "what_happened"))["outages"]

    assert outage["state"] == "unknown"
    assert outage["duration_seconds"] == 60


async def test_the_agents_of_one_check_make_one_outage(db: AsyncSession) -> None:
    """Of a replicate check, each agent's own: one that succeeds meanwhile neither
    ends the other's outage nor starts a second."""
    now = utc_now()
    one, two = make_agent(tags=["edge"]), make_agent(tags=["edge"])
    db.add_all([one, two])
    await db.flush()
    check = make_check(
        agent_id=one.id,
        assignment_mode="replicate",
        agent_selector={"tags": ["edge"], "match": "all"},
    )
    db.add(check)
    await db.flush()
    db.add_all(_results(check.id, one.id, now, "..xxxx..", error="one"))
    db.add_all(
        _results(check.id, two.id, now - timedelta(seconds=20), "...xxxx.", error="two")
    )
    await db.flush()

    said = await _call(db, "what_happened", hours=1)

    (outage,) = said["outages"]
    assert (outage["state"], outage["failed_results"]) == ("over", 8)
    assert outage["error"] == "two"


async def test_notifications_stand_beside_the_outage_they_told_of(
    db: AsyncSession,
) -> None:
    now = utc_now()
    agent, check = await _check(db, "...xxx......", now)
    alert, provider = make_alert(name="Ops"), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()

    def _logged(minutes_ago: int, **fields: Any) -> Any:
        return make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=None,
            check_result_timestamp=None,
            sent_at=now - timedelta(minutes=minutes_ago),
            **fields,
        )

    db.add_all(
        [
            _logged(8, check_id=check.id),
            _logged(
                5,
                check_id=check.id,
                status=NotificationStatus.FAILED,
                error_message="HTTP 500",
            ),
            _logged(3, agent_id=agent.id),
        ]
    )
    await db.flush()

    said = await _call(db, "what_happened", hours=1)

    (outage,) = said["outages"]
    assert sorted(n["status"] for n in outage["notices"]) == ["failed", "sent"]
    assert {n["why_not_sent"] for n in outage["notices"]} == {None, "HTTP 500"}
    assert [n["alert_name"] for n in said["other_notices"]] == ["Ops"]


async def test_a_viewer_reads_no_path_in_an_outages_error(db: AsyncSession) -> None:
    target = f"https://shop.test/{SECRET_PATH}"
    agent, check = await setup_agent_with_check(db, target=target)
    db.add_all(
        _results(check.id, agent.id, utc_now(), ".x", error=f"GET {target} refused")
    )
    await db.flush()

    viewer = await _call(db, "what_happened")
    editor = await _call(db, "what_happened", role="editor")

    assert SECRET_PATH not in str(viewer)
    assert SECRET_PATH in editor["outages"][0]["error"]


async def test_the_list_is_cut_and_the_count_is_not(db: AsyncSession) -> None:
    await _check(db, ".x.x.x.x.", utc_now())

    said = await _call(db, "what_happened", limit=2)

    assert (len(said["outages"]), said["outage_count"]) == (2, 4)


# ── How the fleet is ───────────────────────────────────────────────────────────


async def test_a_fleet_with_nothing_wrong_is_healthy(db: AsyncSession) -> None:
    await _check(db, "......", utc_now())

    health = await _call(db, "fleet_health")

    assert health["healthy"] is True
    assert health["counts"]["checks_up"] == 1
    assert health["server_version"] == settings.app_version


async def test_what_needs_a_look_is_named(db: AsyncSession) -> None:
    now = utc_now()
    await _check(db, "..xx", now, display_name="down")
    await _check(db, ".x.x.x.", now, display_name="flapping")
    await _check(db, "..", now - timedelta(hours=2), display_name="silent")
    await _check(db, "xxxx", now, display_name="off", enabled=False)

    health = await _call(db, "fleet_health")

    assert health["healthy"] is False
    assert [c["check_name"] for c in health["down"]] == ["down"]
    assert health["down"][0]["last_success_at"] is not None
    assert [(c["check_name"], c["outages"]) for c in health["flapping"]] == [
        ("flapping", 3)
    ]
    assert [c["check_name"] for c in health["silent"]] == ["silent"]


async def test_agents_in_trouble_say_why(db: AsyncSession) -> None:
    long_ago = utc_now() - timedelta(hours=3)
    ours = settings.app_version
    db.add_all(
        [
            make_agent(agent_name="fine", version=ours),
            make_agent(agent_name="behind", version="2020.01.0"),
            make_agent(agent_name="gone", last_seen=long_ago),
            make_agent(agent_name="new", approval_status="pending"),
            make_agent(agent_name="held", approval_status="disabled"),
            make_agent(agent_name="fast", clock_ahead_seconds=400),
            make_agent(agent_name="refused", dead_letter_count=4),
        ]
    )
    await db.flush()

    agents = {
        a["agent_name"]: " ".join(a["problems"])
        for a in (await _call(db, "fleet_health"))["agents"]
    }

    assert set(agents) == {"behind", "gone", "new", "fast", "refused"}
    assert "Runs 2020.01.0" in agents["behind"]
    assert "Offline" in agents["gone"]
    assert "approval" in agents["new"]
    assert "7 min fast" in agents["fast"]
    assert "4 report batches" in agents["refused"]


async def test_a_check_slower_than_its_usual_week_is_named(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = utc_now()
    _, slow = await _check(db, "..", now, display_name="slow")
    _, steady = await _check(db, "..", now, display_name="steady")
    _, quick = await _check(db, "..", now, display_name="quick")

    class _Row:
        def __init__(self, check_id: UUID, recent: float, usual: float) -> None:
            self.check_id = check_id
            self.recent_ms, self.usual_ms = recent, usual
            self.recent_count, self.usual_hours = 60, 100

    async def _times(db: AsyncSession, **window: datetime) -> list[_Row]:
        return [
            _Row(slow.id, 900.0, 100.0),
            _Row(steady.id, 190.0, 100.0),
            _Row(quick.id, 12.0, 4.0),
        ]

    monkeypatch.setattr(OutageHistoryCRUD, "response_times", _times)

    health = await _call(db, "fleet_health")

    assert [(c["check_name"], c["recent_ms"]) for c in health["slow"]] == [
        ("slow", 900.0)
    ]


async def test_the_response_times_query_reads_the_hourly_aggregate(
    db: AsyncSession,
) -> None:
    """Nothing materialized: no usual time, so no check is judged by one."""
    now = utc_now()
    await _check(db, "......", now)
    await db.execute(text("SELECT 1 FROM check_results_hourly LIMIT 1"))

    rows = await OutageHistoryCRUD.response_times(
        db, recent_since=now - timedelta(hours=1), usual_since=now - timedelta(days=7)
    )

    assert rows == []


# ── Whether an alert would tell ────────────────────────────────────────────────


async def _covered(
    db: AsyncSession,
    *,
    alert: dict[str, Any] | None = None,
    pair: dict[str, Any] | None = None,
    provider: dict[str, Any] | None = None,
    **check_fields: Any,
) -> str:
    """A check with one alert, one provider: the check's id."""
    _, check = await _check(db, "...", utc_now(), **check_fields)
    rule = make_alert(name="Ops", **(alert or {}))
    channel = make_notification_provider(friendly_name="Mail", **(provider or {}))
    db.add_all([rule, channel])
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(
                alert_id=rule.id, check_id=check.id, **(pair or {})
            ),
            make_alert_notification_mapping(
                alert_id=rule.id, notification_provider_id=channel.id
            ),
        ]
    )
    await db.flush()
    return str(check.id)


async def test_an_alert_with_nothing_in_its_way_would_tell(db: AsyncSession) -> None:
    check_id = await _covered(db)

    said = await _call(db, "explain_alerts", check_id=check_id)

    assert (said["would_tell"], said["status"]) == (True, "up")
    (alert,) = said["alerts"]
    assert (alert["alert_name"], alert["held_by"]) == ("Ops", [])
    assert [(p["provider_name"], p["held_by"]) for p in alert["providers"]] == [
        ("Mail", None)
    ]
    assert alert["last_notice"] is None


@pytest.mark.parametrize(
    ("setup", "why"),
    [
        ({"alert": {"is_enabled": False}}, "The alert is off"),
        (
            {"pair": {"snoozed_until": utc_now() + timedelta(hours=1)}},
            "Snoozed for this check",
        ),
        ({"enabled": False}, "The check is disabled"),
        ({"provider": {"is_enabled": False}}, "The provider is off"),
    ],
    ids=["alert off", "snoozed", "check off", "provider off"],
)
async def test_what_holds_an_alert_back_is_named(
    db: AsyncSession, setup: dict[str, Any], why: str
) -> None:
    check_id = await _covered(db, **setup)

    said = await _call(db, "explain_alerts", check_id=check_id)

    assert said["would_tell"] is False
    assert why in str(said["alerts"])


async def test_a_parent_that_is_down_holds_its_dependents_alerts(
    db: AsyncSession,
) -> None:
    _, parent = await _check(db, "..xx", utc_now(), display_name="router")
    check_id = await _covered(db, depends_on_check_id=parent.id)

    (alert,) = (await _call(db, "explain_alerts", check_id=check_id))["alerts"]

    assert "router, is down" in str(alert["held_by"])


async def test_each_check_that_is_down_above_is_named(db: AsyncSession) -> None:
    """The one between is up, and hides nothing above it."""
    now = utc_now()
    _, switch = await _check(db, "..xx", now, display_name="switch")
    _, host = await _check(
        db, "....", now, display_name="host", depends_on_check_id=switch.id
    )
    _, vm = await _check(
        db, "..xx", now, display_name="vm", depends_on_check_id=host.id
    )
    check_id = await _covered(db, depends_on_check_id=vm.id)

    said = await _call(db, "explain_alerts", check_id=check_id)

    (alert,) = said["alerts"]
    assert alert["held_by"] == [
        "The check it depends on, vm, is down",
        "switch, which it depends on through vm, is down",
    ]
    assert said["would_tell"] is False


async def test_an_alert_that_leaves_the_check_out_says_why(db: AsyncSession) -> None:
    check_id = await _covered(db, pair={"is_enabled": False})
    db.add(
        make_alert(
            name="Web only",
            is_global=True,
            trigger_config={
                "on_status": ["error"],
                "consecutive_failures": 1,
                "check_filters": {"check_types": ["http"]},
            },
        )
    )
    await db.flush()

    said = await _call(db, "explain_alerts", check_id=check_id)

    assert (said["alerts"], said["would_tell"]) == ([], False)
    assert sorted(said["not_covering"]) == [
        "Ops: switched off for this check",
        "Web only: its filters leave this check out",
    ]


async def test_an_unknown_check_is_not_found(db: AsyncSession) -> None:
    token = (await make_mcp_token(db, "viewer", ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        refused = await mcp.refused("explain_alerts", {"check_id": str(uuid4())})
    assert "not found" in refused.lower()


@pytest.mark.parametrize(
    ("tool", "scopes"),
    [
        ("what_happened", ["checks:read"]),
        ("fleet_health", ["checks:read"]),
        ("explain_alerts", ["checks:read", "alerts:read"]),
    ],
)
async def test_each_needs_every_family_it_reads(
    db: AsyncSession, tool: str, scopes: list[str]
) -> None:
    token = (await make_mcp_token(db, "viewer", scopes))[1]
    async with mcp_client(token) as mcp:
        assert tool not in await mcp.tools()
        assert "FORBIDDEN" in await mcp.refused(tool, {})
