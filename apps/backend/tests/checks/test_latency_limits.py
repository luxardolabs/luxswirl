"""A check's own latency limits.

Over `latency_warn_ms` a check that is up is degraded: it stays up, and every place
that draws it says so in a word, by the slowest of its agents' latest results. Over
`latency_fail_ms` its agent fails the run, so only an agent that can is given it.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import ValidationException
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.status_page_model import StatusPage
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    registry,
)
from app.services.views.status_pages_view_service import public_renders
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_LATENCY_LIMIT
from fixtures.check_runs import (
    CHECKS,
    PASSED,
    add_agent,
    answer,
    api,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.mcp_wire import user_with_token
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ADMIN = "/api/v1/admin"
AGENT_API = "/api/v1/agent"
WARN = 500


@pytest_asyncio.fixture
async def http() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    public_renders.clear()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as client:
        yield client
    limiter.reset()
    public_renders.clear()


async def _agent(db: AsyncSession, *, able: bool = True, **fields: Any) -> Agent:
    agent = make_agent(features=list(AGENT_FEATURES) if able else [], **fields)
    db.add(agent)
    await db.flush()
    return agent


async def _check(
    db: AsyncSession, *latencies: float | None, warn: int | None = WARN, **fields: Any
) -> Check:
    """A check whose agents' latest results took these; None is a failure. Several
    make it a replicate check, the first the newest."""
    agents = [await _agent(db) for _ in latencies]
    many = len(agents) > 1
    check = make_check(
        agent_id=agents[0].id,
        latency_warn_ms=warn,
        assignment_mode="replicate" if many else "manual",
        agent_selector=(
            {"agent_ids": [a.agent_name for a in agents]} if many else None
        ),
        **fields,
    )
    db.add(check)
    await db.flush()
    for age, (agent, latency) in enumerate(zip(agents, latencies, strict=True)):
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                success=latency is not None,
                latency_ms=latency,
                timestamp=utc_now() - timedelta(seconds=20 + age),
            )
        )
    await db.flush()
    return check


async def _slow(db: AsyncSession, check: Check) -> float | None:
    current = await CheckResultCoreService.get_current_results_batch(db, [check.id])
    slow: float | None = current[check.id].slow_ms if check.id in current else None
    return slow


# ── which latency is judged ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("latencies", "slow"),
    [
        ((501.0,), 501.0),
        ((500.0,), None),
        ((40.0, 900.0), 900.0),
        ((900.0, 40.0), 900.0),
        ((900.0, None), None),
        ((40.0, 60.0), None),
    ],
)
async def test_the_slowest_agent_that_runs_it_is_judged(
    db: AsyncSession, latencies: tuple[float | None, ...], slow: float | None
) -> None:
    check = await _check(db, *latencies)

    assert await _slow(db, check) == slow


@pytest.mark.parametrize("fields", [{"warn": None}, {"enabled": False}])
async def test_a_check_with_no_limit_or_switched_off_is_not_degraded(
    db: AsyncSession, fields: dict[str, Any]
) -> None:
    check = await _check(db, 900.0, **fields)

    assert await _slow(db, check) is None


async def test_an_agent_that_stopped_does_not_degrade_it(db: AsyncSession) -> None:
    check = await _check(db, 40.0, 60.0)
    stopped = await _agent(db)
    check.agent_selector = {
        "agent_ids": [*(check.agent_selector or {})["agent_ids"], stopped.agent_name]
    }
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=stopped.id,
            latency_ms=900.0,
            timestamp=utc_now() - timedelta(hours=1),
        )
    )
    await db.flush()

    assert await _slow(db, check) is None


# ── what is shown ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("latency", "degraded"), [(900.0, True), (40.0, False)])
async def test_the_admin_api_says_so_beside_an_unchanged_status(
    db: AsyncSession, http: AsyncClient, latency: float, degraded: bool
) -> None:
    check = await _check(db, latency)
    _, token = await user_with_token(db, "viewer", ["*:read"])
    auth = {"Authorization": f"Bearer {token}"}

    one = api_body(await http.get(f"{ADMIN}/checks/{check.id}", headers=auth))
    page = api_body(await http.get(f"{ADMIN}/checks", headers=auth))
    up = api_body(
        await http.get(f"{ADMIN}/checks", params={"status": "up"}, headers=auth)
    )

    assert one["latest_status"] == "up"
    assert (one["degraded"], one["slowest_latency_ms"]) == (
        degraded,
        latency if degraded else None,
    )
    assert page["items"][0]["degraded"] is degraded
    assert [each["id"] for each in up["items"]] == [str(check.id)]
    assert one["success_rate_24h"] == 100


async def test_the_dashboard_and_the_panel_say_degraded(db: AsyncSession) -> None:
    check = await _check(db, 900.0, display_name="slow one")

    async with web_client_as(db, "viewer") as browser:
        rows = (await browser.get("/dashboard")).text
        panel = (await browser.get(f"/check/{check.id}")).text

    assert re.search(r">\s*Degraded\s*</span>", rows)
    assert "1 degraded" in rows and "⚠ Degraded" in rows
    assert "Degraded: up, but 900 ms is over its 500 ms limit" in panel


async def _public(
    db: AsyncSession, http: AsyncClient, checks: list[Check], minutes: int = 30
) -> str:
    page = StatusPage(
        name="Ops",
        slug=f"p-{uuid4().hex[:8]}",
        is_public=True,
        items=[
            {
                "type": "group",
                "name": "All",
                "checks": [str(check.id) for check in checks],
            },
            {"type": "check", "check_id": str(checks[0].id)},
        ],
    )
    db.add(page)
    await db.flush()
    answer = await http.get(
        f"/status/{page.slug}/partial", params={"time_range": minutes}
    )
    assert answer.status_code == 200, answer.text[:300]
    return answer.text


@pytest.mark.parametrize("minutes", [30, 60])
async def test_a_status_page_with_a_slow_check_says_degraded_performance(
    db: AsyncSession, http: AsyncClient, minutes: int
) -> None:
    checks = [await _check(db, 900.0), await _check(db, 40.0)]
    body = await _public(db, http, checks, minutes)

    assert body.count("⚠ Degraded") == 2

    assert "Degraded Performance" in body
    assert "1 of 2 services slower than expected, none down" in body
    assert "1 Degraded" in body
    assert body.count("Degraded: 900 ms") == 2
    assert "All Systems Operational" not in body
    assert re.search(r">100(\.0)?%<", body)


async def test_a_check_that_is_down_still_decides_the_verdict(
    db: AsyncSession, http: AsyncClient
) -> None:
    body = await _public(db, http, [await _check(db, 900.0), await _check(db, None)])

    assert "Partial Service Disruption" in body
    assert "1 of 2 services experiencing issues, 1 slower than expected" in body


async def test_fleet_health_lists_it(db: AsyncSession) -> None:
    check = await _check(db, 900.0)

    health = await InsightCoreService.fleet_health(db)

    assert health.counts["checks_degraded"] == 1
    assert health.counts["checks_up"] == 1
    assert [(d.check_id, d.latency_ms) for d in health.degraded] == [(check.id, 900.0)]
    assert health.healthy is False


async def test_the_metrics_have_a_series_of_their_own(db: AsyncSession) -> None:
    agent = await _agent(db)
    check = make_check(agent_id=agent.id, latency_warn_ms=WARN)
    labels = {
        "agent": str(agent.agent_name),
        "check": check.display_name,
        "type": "ping",
        "target": check.target,
    }

    def shown(latency: float | None) -> tuple[float | None, float | None]:
        MetricsCollectorCoreService.update_check_result(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                success=latency is not None,
                latency_ms=latency,
            ),
            check,
            agent,
        )
        return (
            registry.get_sample_value("luxswirl_check_degraded", labels),
            registry.get_sample_value("luxswirl_check_success", labels),
        )

    assert [shown(ms) for ms in (900.0, 40.0, None)] == [(1, 1), (0, 1), (0, 0)]
    check.latency_warn_ms = None
    assert shown(900.0) == (None, 1)


# ── setting them ─────────────────────────────────────────────────────────────


def _new(**fields: Any) -> CheckCreate:
    return CheckCreate(
        display_name="c", check_type="ping", target="192.0.2.1", **fields
    )


@pytest.mark.parametrize("warn", [500, 600])
async def test_a_warning_at_or_past_the_failure_is_refused(
    db: AsyncSession, warn: int
) -> None:
    agent = await _agent(db)
    limits = {"latency_warn_ms": warn, "latency_fail_ms": 500}
    with pytest.raises(ValidationException, match="must be below"):
        await CheckCoreService.create_check(db, agent.id, _new(**limits))

    check = await CheckCoreService.create_check(
        db, agent.id, _new(latency_warn_ms=100, latency_fail_ms=500)
    )
    with pytest.raises(ValidationException, match="must be below"):
        await CheckCoreService.update_check(
            db, check.id, CheckUpdate(latency_warn_ms=warn)
        )


@pytest.mark.parametrize("typed", ["1e3", "600.5", "soon"])
async def test_a_limit_the_form_cannot_read_is_refused(
    db: AsyncSession, typed: str
) -> None:
    check = await CheckCoreService.create_check(
        db, (await _agent(db)).id, _new(latency_warn_ms=100)
    )
    async with web_client_as(db, "editor") as web:
        answer = await web.post(
            f"/checks/{check.id}/update",
            data={
                "agent_id": str(check.agent_id),
                "check_type": "ping",
                "display_name": "c",
                "target": "192.0.2.1",
                "interval": "60",
                "timeout_seconds": "10",
                "enabled": "true",
                "latency_warn_ms": typed,
            },
        )
    assert "whole number of milliseconds" in answer.text + str(answer.headers)
    await db.refresh(check)
    assert check.latency_warn_ms == 100


async def test_crossed_limits_in_a_bulk_create_are_refused_at_once(
    db: AsyncSession, http: AsyncClient
) -> None:
    agent = await _agent(db)
    _, token = await user_with_token(db, "editor", ["*"])
    item = {"url": "https://example.com", "latency_warn_ms": 9, "latency_fail_ms": 5}
    answer = await http.post(
        "/api/v1/admin/checks/bulk/create",
        json={"agent_id": str(agent.id), "items": [item]},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert answer.status_code == 422 and "must be below" in answer.text


async def test_only_an_agent_that_can_fail_a_slow_run_is_given_the_limit(
    db: AsyncSession,
) -> None:
    old = await _agent(db, able=False, agent_name="old-one")

    kept = await CheckCoreService.create_check(db, old.id, _new(latency_warn_ms=100))
    with pytest.raises(ValidationException, match="old-one"):
        await CheckCoreService.update_check(
            db, kept.id, CheckUpdate(latency_fail_ms=500)
        )


async def test_the_form_saves_shows_and_clears_both(db: AsyncSession) -> None:
    agent = await _agent(db)
    form = {
        "agent_id": str(agent.id),
        "check_type": "ping",
        "display_name": "limits",
        "target": "192.0.2.1",
        "interval": "60",
        "timeout_seconds": "10",
        "enabled": "true",
        "latency_warn_ms": "250",
        "latency_fail_ms": "2000",
    }
    async with web_client_as(db, "editor") as browser:
        made = await browser.post("/checks/create", data=form)
        assert made.status_code == 200, made.text[:300]
        (check,), _ = await CheckCoreService.list_checks(db, search="limits")
        assert (check.latency_warn_ms, check.latency_fail_ms) == (250, 2000)

        shown = (await browser.get(f"/checks/{check.id}/edit-form")).text
        assert re.search(r'<label[^>]*for="check-latency-warn-ms"', shown)
        assert re.search(r'name="latency_fail_ms"[^>]*value="2000"', shown)

        form["latency_fail_ms"] = ""
        await browser.post(f"/checks/{check.id}/update", data=form)
    await db.refresh(check)
    assert (check.latency_warn_ms, check.latency_fail_ms) == (250, None)


async def test_a_clone_and_an_export_carry_both(
    db: AsyncSession, http: AsyncClient
) -> None:
    agent = await _agent(db)
    check = await CheckCoreService.create_check(
        db, agent.id, _new(latency_warn_ms=100, latency_fail_ms=500)
    )
    _, token = await user_with_token(db, "admin", ["*"])
    auth = {"Authorization": f"Bearer {token}"}

    clone = api_body(
        await http.post(
            f"{ADMIN}/checks/{check.id}/clone",
            json={"display_name": "copy"},
            headers=auth,
        )
    )
    export = await http.get(f"{ADMIN}/agents/{agent.id}/checks/export", headers=auth)

    assert (clone["latency_warn_ms"], clone["latency_fail_ms"]) == (100, 500)
    assert json.dumps(api_body(export)).count('"latency_fail_ms": 500') == 2


async def test_a_limit_taken_off_takes_its_series_at_the_next_scrape(
    db: AsyncSession,
) -> None:
    check = await _check(db, 900.0)
    await db.refresh(check, ["agent"])
    agent = check.agent
    MetricsCollectorCoreService.update_check_result(
        make_check_result(check_id=check.id, agent_id=agent.id, latency_ms=900.0),
        check,
        agent,
    )
    labels = {
        "agent": str(agent.agent_name),
        "check": check.display_name,
        "type": "ping",
        "target": check.target,
    }
    await MetricsCollectorCoreService.refresh_agent_status(db)
    assert registry.get_sample_value("luxswirl_check_degraded", labels) == 1

    check.latency_warn_ms = None
    await db.flush()
    await MetricsCollectorCoreService.refresh_agent_status(db)

    assert registry.get_sample_value("luxswirl_check_degraded", labels) is None
    assert registry.get_sample_value("luxswirl_check_success", labels) == 1


async def test_a_figure_just_over_the_limit_reads_as_over_it(db: AsyncSession) -> None:
    check = await _check(db, 500.4)

    async with web_client_as(db, "viewer") as browser:
        panel = (await browser.get(f"/check/{check.id}")).text

    assert "501 ms is over its 500 ms limit" in panel


async def test_a_check_tried_or_run_now_is_held_to_its_limit(db: AsyncSession) -> None:
    """The agent is sent the limit; one too old to judge by it is not asked."""
    agent = await add_agent(db)
    old = await add_agent(
        db, features=[f for f in AGENT_FEATURES if f != FEATURE_LATENCY_LIMIT]
    )
    editor = await token_of(db, "editor")
    limits = {"latency_warn_ms": 200, "latency_fail_ms": 900}
    async with api() as client:

        async def tried(on: Agent, **fields: Any) -> tuple[int, str]:
            asked = await client.post(
                f"{CHECKS}/test", json=http_body(on.id, **fields), headers=editor
            )
            return asked.status_code, asked.text

        assert (await tried(agent, **limits))[0] == 202
        (order,) = await orders(client, agent.id)
        assert order["check"]["latency_fail_ms"] == 900
        await answer(client, order["run_id"], PASSED)

        code, said = await tried(old, **limits)
        assert code == 422 and "latency_fail_ms" in said
        assert (await tried(old, latency_warn_ms=200))[0] == 202
        assert (await tried(agent, latency_warn_ms=900, latency_fail_ms=900))[0] == 422

        check = make_check(
            agent_id=agent.id, check_type="http", target="https://example.com", **limits
        )
        db.add(check)
        await db.flush()
        asked = await client.post(f"{CHECKS}/{check.id}/run", json={}, headers=editor)
        assert asked.status_code == 202, asked.text
        (order,) = await orders(client, agent.id)
        assert order["check"]["latency_fail_ms"] == 900
