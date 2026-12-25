"""What the insight tools make of outages seen by several agents, or older than a week,
and what explain_alerts makes of settings an older release stored."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.models.maintenance_job_model import MaintenanceJob
from app.models.notification_log_model import NotificationLog
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.insight_core_service import InsightCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_log,
    make_notification_provider,
    make_user,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MIN = timedelta(minutes=1)
DAY = timedelta(days=1)


async def _call(
    db: AsyncSession, tool: str, role: str = "viewer", **arguments: Any
) -> Any:
    token = (await make_mcp_token(db, role, ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


def _results(
    check: Check, agent: Agent, last: Any, shape: str, step: int = 60
) -> list[Any]:
    return [
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=last - timedelta(seconds=step * (len(shape) - 1 - place)),
            success=mark == ".",
        )
        for place, mark in enumerate(shape)
    ]


async def _pool(db: AsyncSession, mode: str) -> tuple[Agent, Agent, Check]:
    first, second = make_agent(tags=["edge"]), make_agent(tags=["edge"])
    db.add_all([first, second])
    await db.flush()
    check = make_check(
        agent_id=second.id,
        assignment_mode=mode,
        agent_selector={"tags": ["edge"], "match": "all"},
    )
    db.add(check)
    await db.flush()
    return first, second, check


async def _alert(db: AsyncSession, check: Check, **fields: Any) -> tuple[Any, Any]:
    alert, provider = make_alert(**fields), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=alert.id, check_id=check.id),
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()
    return alert, provider


def _told(alert: Any, provider: Any, check: Check, at: Any) -> Any:
    return make_notification_log(
        alert_id=alert.id,
        notification_provider_id=provider.id,
        check_result_id=None,
        check_result_timestamp=at,
        check_id=check.id,
        sent_at=at,
        notification_hash="status:down",
        reached=True,
    )


@pytest.mark.parametrize("days", [6, 12])
async def test_a_long_outage_told_when_it_began_reads_as_told(
    db: AsyncSession, days: int
) -> None:
    """One check down for days, told of once, as status_change does."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db, interval_seconds=600)
    steps = days * 144
    db.add_all(_results(check, agent, now, "." + "x" * (steps + 1), step=600))
    alert, provider = await _alert(db, check)
    db.add(_told(alert, provider, check, now - days * DAY))
    await db.flush()
    (outage,) = (await _call(db, "what_happened"))["outages"]
    seen = (outage["told"], outage["notice_count"], outage["started_at"])
    assert outage["told"], seen


@pytest.mark.parametrize("older_first", [True, False])
async def test_two_sites_down_since_before_the_window(
    db: AsyncSession, older_first: bool
) -> None:
    """A replicate check: one site down ten hours and told of, the other two. Only
    the second at which each reports differs."""
    now = utc_now()
    one, two, check = await _pool(db, "replicate")
    # The window begins an hour ago; whichever reports 5 s after that is read first.
    early, late = now - timedelta(seconds=50), now - timedelta(seconds=20)
    older, newer = (early, late) if older_first else (late, early)
    db.add_all(_results(check, one, older, "." + "x" * 600))
    db.add_all(_results(check, two, newer, "." + "x" * 120))
    alert, provider = await _alert(db, check)
    db.add(_told(alert, provider, check, older - 599 * MIN))
    await db.flush()
    (outage,) = (await _call(db, "what_happened", hours=1))["outages"]
    seen = (outage["told"], outage["duration_seconds"] // 60)
    assert outage["duration_seconds"] > 590 * 60, seen
    assert outage["told"], seen


@pytest.mark.parametrize("moved", [False, True])
async def test_a_failover_before_the_window(db: AsyncSession, moved: bool) -> None:
    """A distribute check down three hours moved to another agent 65 minutes ago."""
    now = utc_now()
    one, two, check = await _pool(db, "distribute")
    if moved:
        one.last_seen = now - 70 * MIN
        db.add_all(_results(check, one, now - 70 * MIN, "." + "x" * 110))
        # Its first result there is just inside the window.
        db.add_all(_results(check, two, now, "x" * 60))
    else:
        db.add_all(_results(check, two, now, "." + "x" * 180))
    alert, provider = await _alert(db, check)
    db.add(_told(alert, provider, check, now - 179 * MIN))
    await db.flush()
    (outage,) = (await _call(db, "what_happened", hours=1))["outages"]
    seen = (
        outage["told"],
        outage["began_earlier"],
        outage["duration_seconds"] // 60,
    )
    assert outage["told"], seen
    assert outage["began_earlier"], seen


@pytest.mark.parametrize("elsewhere", [False, True])
async def test_two_outages_in_one_hour_with_the_check_up_elsewhere(
    db: AsyncSession, elsewhere: bool
) -> None:
    """Down 3 minutes, up 30 (at the other agent, or the same), down 3, up."""
    now = utc_now()
    hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    one, two, check = await _pool(db, "distribute")
    between = two if elsewhere else one
    db.add_all(_results(check, one, hour + 5 * MIN, "xxx"))
    db.add_all(_results(check, between, hour + 36 * MIN, "." * 30))
    db.add_all(_results(check, one, hour + 45 * MIN, "xxx"))
    db.add_all(_results(check, two, now, "." * 70))
    await db.flush()
    outages = (await _call(db, "what_happened"))["outages"]
    seen = [
        (o["state"], o["duration_seconds"] // 60, o["failed_results"]) for o in outages
    ]
    assert len(outages) == 2, seen


@pytest.mark.parametrize("on_status", [["error"], ["success"]])
async def test_an_alert_that_never_fires_on_a_failure(
    db: AsyncSession, on_status: list[str]
) -> None:
    """Stored before `error` was required: judged by the decision itself."""
    agent, check = await setup_agent_with_check(db)
    db.add_all(_results(check, agent, utc_now() - MIN, "..."))
    alert, _ = await _alert(db, check, trigger_config={"on_status": on_status})
    said = await _call(db, "explain_alerts", check_id=str(check.id))
    failed = make_check_result(check_id=check.id, agent_id=agent.id, success=False)
    db.add(failed)
    await db.flush()
    await AlertEvaluationCoreService.evaluate_check_result(db, failed)
    rows = (
        await db.scalars(
            select(NotificationLog).where(NotificationLog.alert_id == alert.id)
        )
    ).all()
    assert said["would_tell"] is bool(rows), (said["would_tell"], len(rows))


@pytest.mark.parametrize("known", [True, False])
async def test_a_provider_of_an_unknown_type(db: AsyncSession, known: bool) -> None:
    agent, check = await setup_agent_with_check(db)
    db.add_all(_results(check, agent, utc_now() - MIN, "..."))
    _, provider = await _alert(db, check)
    if not known:
        await db.execute(
            text(
                "UPDATE notification_providers SET provider_type = 'pager' WHERE id = :i"
            ),
            {"i": provider.id},
        )
        await db.refresh(provider)
        assert provider.provider_type is None
    said = await _call(db, "explain_alerts", check_id=str(check.id))
    assert said["would_tell"] is known, said["alerts"][0]["providers"]


async def test_a_snooze_a_parent_and_a_global_filter(db: AsyncSession) -> None:
    """Control: each holds the alert, or leaves the check out."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db, tags=["lab"])
    parent = make_check(agent_id=agent.id)
    db.add(parent)
    await db.flush()
    db.add_all(_results(check, agent, now, "..."))
    db.add_all(_results(parent, agent, now, "..x"))
    await _alert(
        db,
        check,
        is_global=True,
        trigger_config={"check_filters": {"exclude_tags": ["lab"]}},
    )
    said = await _call(db, "explain_alerts", check_id=str(check.id))
    assert (said["alerts"], len(said["not_covering"])) == ([], 1)
    await _alert(db, check)
    check_id = str(check.id)
    said = await _call(db, "explain_alerts", check_id=check_id)
    assert said["would_tell"]
    check.depends_on_check_id = parent.id
    await db.flush()
    db.expire_all()
    said = await _call(db, "explain_alerts", check_id=check_id)
    assert not said["would_tell"]


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _bearer(db: AsyncSession, role: str, scopes: list[str]) -> dict[str, str]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    made = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=scopes)
    )
    return {"Authorization": f"Bearer {made[1]}"}


async def test_each_insight_route_needs_every_family(
    db: AsyncSession, client: AsyncClient
) -> None:
    _, check = await setup_agent_with_check(db)
    base = "/api/v1/admin/checks"
    needs = {
        f"{base}/outages": ["checks:read", "notifications:read"],
        f"{base}/fleet-health": ["checks:read", "agents:read"],
        f"{base}/{check.id}/alerts": [
            "checks:read",
            "alerts:read",
            "notifications:read",
        ],
    }
    seen = {}
    for path, scopes in needs.items():
        whole = await _bearer(db, "viewer", scopes)
        seen[path, "all"] = (await client.get(path, headers=whole)).status_code
        for left_out in scopes:
            some = [s for s in scopes if s != left_out]
            headers = await _bearer(db, "admin", some)
            answer = await client.get(path, headers=headers)
            seen[path, left_out] = answer.status_code
    wrong = {k: v for k, v in seen.items() if v != (200 if k[1] == "all" else 403)}
    assert wrong == {}


async def test_a_test_send_of_a_check_needs_to_read_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    _, check = await setup_agent_with_check(db)
    path = f"/api/v1/admin/notification-providers/{uuid4()}/test"
    narrow = await _bearer(db, "editor", ["notifications:*"])
    refused = await client.post(
        path, params={"check_id": str(check.id)}, headers=narrow
    )
    viewer = await _bearer(db, "viewer", ["*"])
    as_viewer = await client.post(
        path, params={"check_id": str(check.id)}, headers=viewer
    )
    assert (refused.status_code, as_viewer.status_code) == (403, 403)


async def test_job_tools_by_role_and_scope(db: AsyncSession) -> None:
    for role, scopes in (("viewer", ["*"]), ("editor", ["jobs:read", "checks:*"])):
        token = (await make_mcp_token(db, role, scopes))[1]
        async with mcp_client(token) as mcp:
            shown = await mcp.tools()
            assert not {"cancel_job", "delete_job"} & shown.keys()
            for tool in ("cancel_job", "delete_job"):
                refused = await mcp.refused(tool, {"job_id": str(uuid4())})
                assert "not found" not in refused.lower()


async def test_bulk_by_filter_for_an_editor(db: AsyncSession) -> None:
    """A search on the target's path selects what list_checks lists, a synthetic
    check refuses the whole, and empty filters mean every check, by count."""
    agent, check = await setup_agent_with_check(
        db, check_type="http", target="https://a.test/deep-path"
    )
    db.add(make_check(agent_id=agent.id))
    await db.flush()
    token = (await make_mcp_token(db, "editor", ["checks:*"]))[1]
    change = {"interval_seconds": 300}
    async with mcp_client(token) as mcp:
        counted = await mcp.call("count_checks", {"search": "deep-path"})
        job = await mcp.call(
            "bulk_update_checks",
            {"filters": {"search": "deep-path"}, "expected_count": 1, **change},
        )
        await mcp.refused(
            "bulk_update_checks", {"filters": {}, "expected_count": 1, **change}
        )
        db.add(make_check(agent_id=agent.id, check_type="synthetic"))
        await db.flush()
        await mcp.refused(
            "bulk_update_checks", {"filters": {}, "expected_count": 3, **change}
        )
    assert "1" in str(counted)
    (stored,) = (await db.scalars(select(MaintenanceJob))).all()
    assert (str(stored.id), stored.params["check_ids"]) == (job["id"], [str(check.id)])


async def test_since_zones_and_the_thirty_day_edge(
    db: AsyncSession, client: AsyncClient
) -> None:
    _, check = await setup_agent_with_check(db)
    headers = await _bearer(db, "viewer", ["checks:read"])
    path = f"/api/v1/admin/checks/{check.id}/history"
    now = utc_now()
    asked = {
        "naive": (now - DAY).replace(tzinfo=None).isoformat(),
        "far zone": (now - DAY).isoformat().replace("+00:00", "-23:59"),
        "first year": "0001-01-01T00:00:00+14:00",
        "last year": "9999-12-31T23:59:59-14:00",
        "just inside": (now - 30 * DAY + MIN).isoformat(),
        "thirty days": (now - 30 * DAY).isoformat(),
    }
    seen = {
        name: (
            await client.get(
                path, params={"since": since, "max_points": 2}, headers=headers
            )
        ).status_code
        for name, since in asked.items()
    }
    assert set(seen.values()) <= {200, 422}, seen
    assert (seen["naive"], seen["just inside"]) == (200, 200), seen
    # "at most 30 days ago", computed by the caller a moment before it is read.
    assert seen["thirty days"] == 200, seen


@pytest.mark.parametrize("hours", [24, 168])
async def test_long_dead_checks_are_read_in_time(db: AsyncSession, hours: int) -> None:
    """100 checks at 60 s, all dead for 15 days, and 100 outages asked for."""
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    agent = make_agent()
    db.add(agent)
    await db.flush()
    made = [make_check(agent_id=agent.id) for _ in range(100)]
    db.add_all(made)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO check_results "
            "(id, check_id, agent_id, timestamp, success, error) "
            "SELECT gen_random_uuid(), c.id, :agent, "
            "  now() - make_interval(mins => m) - make_interval(secs => c.n % 60), "
            "  false, 'refused' "
            "FROM unnest(CAST(:ids AS uuid[])) WITH ORDINALITY AS c(id, n), "
            "  generate_series(0, 21600) AS m"
        ),
        {"agent": agent.id, "ids": [check.id for check in made]},
    )
    await db.execute(text("ANALYZE check_results"))
    started = time.monotonic()
    said = await InsightCoreService.what_happened(db, UserRole.VIEWER, hours, limit=100)
    took = round(time.monotonic() - started, 2)
    assert len(said.outages) == 100
    assert took < 5, took
