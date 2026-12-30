"""Maintenance windows beside a run somebody asked for, an answer judged by assertions,
a certificate seen on a plain port, and what a heartbeat's job said as it failed."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import bcrypt
import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_result_model import CheckResult
from app.models.notification_log_model import NotificationLog
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from fixtures.alert_scene import FIRST, Scene, Wire, make_scene, open_wire
from fixtures.check_runs import (
    CHECKS,
    FAILED,
    KEY,
    answer,
    api,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.heartbeats import job_call, make_heartbeat, watch_all
from fixtures.maintenance import close_window, holds, open_window, release_in
from fixtures.outbox import deliver_in
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SAID = "tar: /srv/db: Cannot open: Permission denied"
QUOTED = "The page's title does not contain 'Welcome': 'Sign in'"


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with api() as c:
        yield c


async def _send(
    db: AsyncSession, who: Agent, scene: Scene, ago: float, **fields: Any
) -> None:
    """One result of the scene's check, stored, decided and delivered."""
    check = scene.check
    sent = await CheckResultCoreService.process_agent_report(
        db,
        AgentReportRequest(
            agent_id=who.id,
            checks=[
                CheckResultCreate(
                    **{
                        "timestamp": utc_now() - timedelta(minutes=ago),
                        "success": False,
                        "check_id": str(check.id),
                        "display_name": check.display_name,
                        "check_type": check.check_type,
                        "target": check.target,
                        **fields,
                    }
                )
            ],
        ),
        verified_key_hash=who.api_key_hash,
    )
    assert sent["results_processed"] == 1, sent
    await deliver_in(db)


async def _web_scene(db: AsyncSession, **check: Any) -> Scene:
    scene = await make_scene(
        db,
        **{"check_type": "http", "target": "https://example.com/health", **check},
    )
    who = scene.agents[0]
    who.api_key_hash = bcrypt.hashpw(KEY.encode(), bcrypt.gensalt(rounds=4)).decode()
    who.features = list(AGENT_FEATURES)
    await db.flush()
    return scene


# ── A run somebody asked for ─────────────────────────────────────────────────


async def test_a_try_inside_says_nothing_and_holds_nothing(
    db: AsyncSession, wire: Wire, client: AsyncClient
) -> None:
    scene = await _web_scene(db)
    who = scene.agents[0]
    window = await open_window(db, agents=[who.id])
    editor = await token_of(db, "editor")
    asked = await client.post(f"{CHECKS}/test", json=http_body(who.id), headers=editor)
    assert asked.status_code == 202, asked.text
    (order,) = await orders(client, who.id)
    assert order["report"] is False
    assert (await answer(client, api_body(asked)["id"], FAILED)).status_code == 200
    await deliver_in(db)
    assert await holds(db) == []
    assert await db.scalar(select(func.count()).select_from(CheckResult)) == 0
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == []


@pytest.mark.parametrize("goes_on", [False, True])
async def test_a_run_asked_for_inside_is_held_as_any_of_the_checks(
    db: AsyncSession, wire: Wire, client: AsyncClient, goes_on: bool
) -> None:
    scene = await _web_scene(db)
    who, check = scene.agents[0], scene.check
    window = await open_window(db, checks=[check.id])
    editor = await token_of(db, "editor")
    asked = await client.post(f"{CHECKS}/{check.id}/run", json={}, headers=editor)
    assert asked.status_code == 202, asked.text
    (order,) = await orders(client, who.id)
    assert order["report"] is True
    # The person is shown it at once, and the agent then reports it as any run.
    run_id = api_body(asked)["id"]
    await answer(client, run_id, FAILED)
    ended = api_body(await client.get(f"{CHECKS}/runs/{run_id}", headers=editor))
    assert ended["result"]["success"] is False
    await _send(db, who, scene, 0.2, error="Expected 200, got 503")
    assert wire.told() == []
    assert await holds(db, still=True) == ["patch night"]
    if not goes_on:
        await _send(db, who, scene, 0.1, success=True, http_status_code=200)
    await close_window(db, window, ago=0)
    await release_in(db)
    assert wire.told() == (["down"] if goes_on else [])


# ── An answer judged by assertions ───────────────────────────────────────────


@pytest.mark.parametrize("goes_on", [False, True])
async def test_a_failed_assertion_is_told_after_in_its_own_words(
    db: AsyncSession, wire: Wire, goes_on: bool
) -> None:
    scene = await _web_scene(
        db,
        check_config={
            "assertions": [{"on": "title", "op": "contains", "value": "Welcome"}],
            "keep_failed_answer": True,
        },
    )
    who = scene.agents[0]
    window = await open_window(db, checks=[scene.check.id])
    await _send(
        db,
        who,
        scene,
        30,
        error=QUOTED,
        error_kind="content_mismatch",
        error_type="unknown_error",
        http_status_code=200,
        response_data="<title>Sign in</title>",
    )
    kept = await db.scalar(select(CheckResult.response_data))
    assert kept == "<title>Sign in</title>"
    if not goes_on:
        await _send(db, who, scene, 20, success=True, http_status_code=200)
    await close_window(db, window)
    assert wire.told() == []
    await release_in(db)
    assert wire.told() == (["down"] if goes_on else [])
    if goes_on:
        assert wire.got[0][1].error_message == QUOTED


# ── A certificate on a plain port ────────────────────────────────────────────


@pytest.mark.parametrize("renewed", [False, True])
async def test_a_certificate_on_a_port_is_told_after_if_it_still_expires(
    db: AsyncSession, wire: Wire, renewed: bool
) -> None:
    def seen(days: int) -> dict[str, Any]:
        expires = utc_now() + timedelta(days=days, hours=1)
        return {
            "response": {
                "ssl_certificate": {
                    "expiration_date": expires.strftime("%b %d %H:%M:%S %Y GMT"),
                    "days_until_expiration": days,
                }
            }
        }

    scene = await make_scene(
        db,
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": {"days_thresholds": [30, 7]},
        },
        check_type="tcp",
        target="mail.example.com:465",
        check_config={"tls": True},
    )
    who = scene.agents[0]
    window = await open_window(db, checks=[scene.check.id])
    await _send(db, who, scene, 30, success=True, latency_ms=4.0, metrics=seen(5))
    if renewed:
        await _send(db, who, scene, 20, success=True, latency_ms=4.0, metrics=seen(89))
    assert wire.told() == []
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ([] if renewed else ["down"])


# ── What a heartbeat's job said ──────────────────────────────────────────────


@pytest.mark.parametrize("put_off", [False, True])
async def test_a_heartbeats_notice_told_after_still_says_what_the_job_said(
    db: AsyncSession, wire: Wire, put_off: bool
) -> None:
    """Held as it was decided, or decided before the window and put off."""
    await watch_all(db)
    check_id, token = await make_heartbeat(db)
    window = None if put_off else await open_window(db, checks=[check_id])
    if put_off:
        wire.dead.add(FIRST)
    await HeartbeatCoreService.record_call(
        db, token, job_call(failed=True, output=SAID)
    )
    await deliver_in(db)
    if window is None:
        window = await open_window(db, checks=[check_id])
        wire.dead.clear()
        await deliver_in(db, now=utc_now() + timedelta(minutes=5))
        row = await db.scalar(select(NotificationLog))
        assert row is not None
        assert row.held_by == "patch night"
    assert wire.told() == []
    await close_window(db, window, ago=0)
    await release_in(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=20))
    assert wire.told() == ["down"]
    assert wire.got[0][1].job_output == SAID
