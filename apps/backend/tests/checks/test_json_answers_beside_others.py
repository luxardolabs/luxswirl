"""A json check's answer beside others: agents of two releases, a check of the same name or
of another type before, and a reader who may not see it whole."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckSharesSeriesException
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.models.status_page_model import StatusPage
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.schemas.check_schema import CheckCreate
from app.services.core.admin_check_result_core_service import (
    AdminCheckResultCoreService,
)
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    registry,
)
from app.services.views.status_pages_view_service import public_renders
from fixtures.alert_scene import FIRST, Scene, Wire, make_scene, open_wire
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outbox import deliver_in
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


def _new_agent(days: float | None, code: int = 200) -> dict[str, Any]:
    """What an updated agent sends; `days` None: the read of the certificate was late."""
    told: dict[str, Any] = {
        "status_code": code,
        "headers": {"set-cookie": "session=abcSECRET", "x-internal": "nodeSECRET"},
        "latency_ms": 12.5,
        "response_size": 13,
    }
    if days is not None:
        ends = utc_now() + timedelta(days=days, hours=1)
        told["ssl_certificate"] = {
            "expiration_date": ends.strftime("%b %d %H:%M:%S %Y GMT"),
            "valid_from": "Jan 01 00:00:00 2026 GMT",
            "issuer": "Example CA",
            "subject": "api.example.test",
        }
    return {
        "http_status_code": code,
        "http_response_time_ms": 12.5,
        "metrics": {"response": told, "attempts": 1},
    }


OLD_AGENT: dict[str, Any] = {"metrics": {"attempts": 1}}


async def _report(
    scene: Scene, who: int, ago: float, said: dict[str, Any], ok: bool = True
) -> None:
    answer = await CheckResultCoreService.process_agent_report(
        scene.db,
        AgentReportRequest(
            agent_id=scene.agents[who].id,
            checks=[
                CheckResultCreate(
                    timestamp=utc_now() - timedelta(minutes=ago),
                    success=ok,
                    latency_ms=12.5,
                    error=None if ok else "Unexpected status code: 503",
                    error_type=None if ok else "unknown_error",
                    error_kind=None if ok else "http_status",
                    check_id=str(scene.check.id),
                    display_name=scene.check.display_name,
                    check_type="json",
                    target="https://api.example.test/",
                    **json.loads(json.dumps(said)),
                )
            ],
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == 1, answer
    await deliver_in(scene.db)


def _details(wire: Wire) -> list[tuple[bool, str]]:
    return [(c.is_recovery, c.detail or "") for at, c in wire.got if at == FIRST]


async def _scene(db: AsyncSession, agents: int, **alert: Any) -> Scene:
    return await make_scene(
        db,
        agents=agents,
        mode="replicate" if agents > 1 else "manual",
        check_type="json",
        interval_seconds=60,
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": {"days_thresholds": [30, 7]},
            "notify_on_recovery": True,
            **alert,
        },
    )


async def test_a_replicate_check_with_one_agent_not_updated(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, 2)
    await _report(scene, 0, 20, OLD_AGENT)
    await _report(scene, 1, 19.9, OLD_AGENT)
    assert _details(wire) == [], "control"
    # Agent 0 is updated: told once, whatever the other says.
    for ago in (18, 17, 16):
        await _report(scene, 0, ago, _new_agent(5))
        await _report(scene, 1, ago - 0.1, OLD_AGENT)
    assert [up for up, _ in _details(wire)] == [False], _details(wire)
    # A read that was late, then the certificate again.
    await _report(scene, 0, 15, _new_agent(None))
    await _report(scene, 0, 14, _new_agent(5))
    assert [up for up, _ in _details(wire)] == [False], _details(wire)
    # Agent 1 is updated and sees the same one.
    await _report(scene, 1, 13, _new_agent(5))
    assert [up for up, _ in _details(wire)] == [False], _details(wire)
    # Renewed: the end is told once every agent sees it.
    await _report(scene, 0, 12, _new_agent(90))
    assert [up for up, _ in _details(wire)] == [False], _details(wire)
    await _report(scene, 1, 11, _new_agent(90))
    await _report(scene, 0, 10, _new_agent(90))
    assert [up for up, _ in _details(wire)] == [False, True], _details(wire)


async def test_the_renewal_is_told_while_the_other_agent_is_not_updated(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, 2)
    await _report(scene, 1, 20, OLD_AGENT)
    await _report(scene, 0, 19, _new_agent(5))
    await _report(scene, 1, 18, OLD_AGENT)
    await _report(scene, 0, 17, _new_agent(90))
    await _report(scene, 1, 16, OLD_AGENT)
    await _report(scene, 1, 15, _new_agent(90))
    assert [up for up, _ in _details(wire)] == [False, True], _details(wire)


async def test_a_failing_json_check_still_tells_of_its_certificate_once(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, 1)
    for ago in (5, 4, 3):
        await _report(scene, 0, ago, _new_agent(5, 503), ok=False)
    await _report(scene, 0, 2, _new_agent(5))
    assert [up for up, _ in _details(wire)] == [False], _details(wire)


# --- series -----------------------------------------------------------------------


def _codes(check: Check) -> list[tuple[str, str]]:
    return sorted(
        (sample.labels["agent"], sample.labels["code"])
        for family in registry.collect()
        for sample in family.samples
        if sample.name == "luxswirl_check_http_status_code"
        and sample.labels.get("check") == check.display_name
    )


async def _measured(db: AsyncSession, kind: str) -> tuple[Agent, Check]:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type=kind, target="https://a.test")
    db.add(check)
    await db.flush()
    return agent, check


def _ran(agent: Agent, check: Check, code: int | None) -> None:
    MetricsCollectorCoreService.update_check_result(
        make_check_result(check_id=check.id, agent_id=agent.id, http_status_code=code),
        check,
        agent,
    )


@pytest.mark.parametrize("then", ["tcp", "synthetic"])
async def test_a_retyped_check_leaves_no_code_behind(
    db: AsyncSession, then: str
) -> None:
    agent, check = await _measured(db, "http")
    name = str(agent.agent_name)
    _ran(agent, check, 200)
    assert _codes(check) == [(name, "200")]
    check.check_type = "json"
    _ran(agent, check, 503)
    assert _codes(check) == [(name, "503")]
    _ran(agent, check, None)
    assert _codes(check) == []
    _ran(agent, check, 404)
    check.check_type = then
    _ran(agent, check, None)
    assert _codes(check) == []


# --- what a viewer reads --------------------------------------------------------------


@pytest.mark.parametrize("was", ["json", "synthetic"])
async def test_what_a_viewer_reads_of_a_json_checks_failure(
    db: AsyncSession, was: str
) -> None:
    agent, check = await _measured(db, was)
    check.check_type = "json"
    await db.flush()
    said = _new_agent(5, 503)
    row = make_check_result(
        check_id=check.id,
        agent_id=agent.id,
        success=False,
        timestamp=utc_now(),
        error="Expected 'yes' at token=tSECRET, found 'bodySECRET'",
        error_type="unknown_error",
        error_kind="content_mismatch",
        response_data="keptSECRET",
        http_status_code=503,
        metrics=json.dumps(said["metrics"]),
    )
    db.add(row)
    await db.flush()
    one = await AdminCheckResultCoreService.get_result(
        db, UserRole.VIEWER, check.id, row.id
    )
    page = await AdminCheckResultCoreService.list_results(
        db, UserRole.VIEWER, check.id, since=None, until=None, page=1, per_page=5
    )
    read = one.model_dump_json() + page.model_dump_json()
    assert "SECRET" not in read
    assert "response_size" not in read


@pytest.mark.parametrize(
    "error",
    [
        "run_check() must return a dictionary with a status: add 'status': 'success' or "
        "'status': 'failure' to every return; https://a.test/reset/pathSECRET",
        "run_check() must return a dictionary with a status of 'success' or 'failure', "
        "and this one is neither; pathSECRET",
        "{'step': 'login', 'error': 'https://a.test/reset/pathSECRET'}",
    ],
)
async def test_a_viewer_reads_no_script_text_of_a_status_refusal(
    db: AsyncSession, error: str
) -> None:
    """Also on a check whose type says nothing of a script, its metrics a size note."""
    for kind, metrics in (
        ("synthetic", {"synthetic": {"status": "failure", "errors": [error]}}),
        ("json", {"metrics_truncated": True, "metrics_original_chars": 70000}),
    ):
        agent, check = await _measured(db, kind)
        row = make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=False,
            timestamp=utc_now(),
            error=error,
            metrics=json.dumps(metrics),
        )
        db.add(row)
        await db.flush()
        read = await AdminCheckResultCoreService.get_result(
            db, UserRole.VIEWER, check.id, row.id
        )
        assert "SECRET" not in read.model_dump_json()


# --- a check left out of an alert ----------------------------------------------------------


@pytest.mark.parametrize("is_global", [True, False], ids=["global", "listed"])
async def test_an_exclude_tag_keeps_a_check_from_a_global_alert_alone(
    db: AsyncSession, wire: Wire, is_global: bool
) -> None:
    """One with its own list tells of every check on it."""
    scene = await make_scene(
        db,
        check_type="json",
        tags=["quiet"],
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": {
                "days_thresholds": [30],
                "check_filters": {"exclude_tags": ["quiet"]},
            },
            "is_global": is_global,
        },
    )
    await _report(scene, 0, 2, _new_agent(5))
    assert bool(_details(wire)) is not is_global, _details(wire)


# --- two checks of one name, one http and one json -------------------------------------------


@pytest.mark.parametrize("placed", ["http", "json"])
async def test_no_two_checks_write_one_status_code_series(
    db: AsyncSession, placed: str
) -> None:
    """An agent's own http check, and a check of the same name and host placed on it by
    another agent's selector: refused when they would share a series, and two series
    where their types tell them apart."""
    owner, runner = make_agent(), make_agent(tags=["lane:prod"])
    db.add_all([owner, runner])
    await db.flush()
    own = make_check(
        agent_id=runner.id,
        display_name="web",
        check_type="http",
        target="https://api.lane.test/a",
    )
    db.add(own)
    await db.flush()
    asked = CheckCreate(
        display_name="web",
        check_type=placed,
        target="https://api.lane.test/b",
        assignment_mode="replicate",
        agent_selector={"tags": ["lane:prod"]},
        **({"json_path": "ok", "expected_value": "yes"} if placed == "json" else {}),
    )
    try:
        other = await CheckCoreService.create_check(db, owner.id, asked)
    except CheckSharesSeriesException:
        return
    _ran(runner, own, 200)
    _ran(runner, other, 503)
    found = {
        (sample.labels["type"], sample.labels["code"])
        for family in registry.collect()
        for sample in family.samples
        if sample.name == "luxswirl_check_http_status_code"
        and sample.labels["agent"] == runner.agent_name
    }
    assert found == {("http", "200"), ("json", "503")}


# --- every way a viewer, and a stranger, may read a json check's answer --------------------


@pytest.mark.parametrize("kind", ["http", "json"])
async def test_no_header_reaches_a_viewer_or_a_stranger(
    db: AsyncSession, kind: str
) -> None:
    agent, check = await _measured(db, kind)
    check.display_name = f"lane-{kind}"
    row = make_check_result(
        check_id=check.id,
        agent_id=agent.id,
        success=False,
        timestamp=utc_now(),
        error="Expected 'yes', found 'bodySECRET'",
        error_type="unknown_error",
        error_kind="content_mismatch",
        response_data="keptSECRET",
        http_status_code=503,
        metrics=json.dumps(_new_agent(5, 503)["metrics"]),
    )
    page = StatusPage(
        slug=f"lane-{kind}",
        name="Lane",
        is_public=True,
        items=[
            {"type": "group", "name": "Core", "order": 0, "checks": [str(check.id)]}
        ],
    )
    db.add_all([row, page])
    await db.flush()
    public_renders.clear()

    read: dict[str, str] = {}
    token = (await make_mcp_token(db, "viewer", ["checks:read"]))[1]
    async with mcp_client(token) as mcp:
        one = {"check_id": str(check.id)}
        for tool, more in (
            ("get_check", {}),
            ("get_check_results", {}),
            ("get_check_result", {"result_id": str(row.id)}),
            ("get_check_history", {}),
            ("get_check_summary", {}),
        ):
            read[tool] = json.dumps(await mcp.call(tool, {**one, **more}))
    async with web_client_as(db, "viewer") as client:
        for path in (f"/check/{check.id}", "/dashboard"):
            said = await client.get(path)
            assert said.status_code == 200, (path, said.status_code)
            read[path] = said.text
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as stranger:
        said = await stranger.get(f"/status/{page.slug}")
        read["public"] = said.text
        assert said.status_code == 200
        assert f"lane-{kind}" in said.text, "control: the check is drawn"
    assert "Example CA" in read[f"/check/{check.id}"], "control"
    leaks = {where for where, text in read.items() if "SECRET" in text}
    assert not leaks


@pytest.mark.parametrize(
    ("was", "now"), [("json", "synthetic"), ("synthetic", "json"), ("json", "ping")]
)
async def test_a_retyped_checks_panel_opens_for_each_role(
    db: AsyncSession, was: str, now: str
) -> None:
    agent, check = await _measured(db, was)
    answered = json.dumps(_new_agent(5, 503)["metrics"])
    script = json.dumps({"synthetic": {"status": "failure", "errors": ["pathSECRET"]}})
    for metrics, ago in ((script, 3), (answered, 2), (script, 1)):
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                success=False,
                timestamp=utc_now() - timedelta(minutes=ago),
                error="pathSECRET",
                metrics=metrics,
            )
        )
    check.check_type = now
    await db.flush()
    for role in ("viewer", "admin"):
        async with web_client_as(db, role) as client:
            said = await client.get(f"/check/{check.id}")
        assert said.status_code == 200, said.text[:500]
        if role == "viewer" and "synthetic" in (was, now):
            assert "SECRET" not in said.text
