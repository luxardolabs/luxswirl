"""A json check's answer in a check run, a notification, a maintenance window and a long
report."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.notifications.providers.webhook import WebhookNotificationProvider
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import Wire, make_scene, open_wire
from fixtures.check_runs import (
    CHECKS,
    add_agent,
    answer,
    api,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.factories import make_check
from fixtures.maintenance import close_window, open_window, release_in
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from test_json_answers_beside_others import _details, _new_agent, _report, _scene

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


def _said(kind: str) -> dict[str, Any]:
    return {
        "timestamp": utc_now().timestamp(),
        "display_name": "tried",
        "check_type": kind,
        "target": "https://example.com/health",
        "success": True,
        "latency_ms": 12.5,
        "error": None,
        **_new_agent(5),
    }


@pytest.mark.parametrize("kind", ["http", "json"])
@pytest.mark.parametrize("saved", [False, True], ids=["test", "run-now"])
async def test_a_run_reads_the_certificate_and_headers(
    db: AsyncSession, kind: str, saved: bool
) -> None:
    agent = await add_agent(db)
    editor, other = await token_of(db, "editor"), await token_of(db, "editor")
    viewer = await token_of(db, "viewer")
    query = {"json_path": "ok", "expected_value": "yes"} if kind == "json" else {}
    async with api() as client:
        if saved:
            check = make_check(
                agent_id=agent.id,
                check_type=kind,
                target="https://example.com/health",
                check_config=query,
            )
            db.add(check)
            await db.flush()
            asked = await client.post(f"{CHECKS}/{check.id}/run", headers=editor)
        else:
            body = http_body(agent.id, check_type=kind, **query)
            asked = await client.post(f"{CHECKS}/test", json=body, headers=editor)
        assert asked.status_code == 202, asked.text
        run = api_body(asked)
        await orders(client, agent.id)
        taken = await answer(client, run["id"], _said(kind))
        assert taken.is_success, taken.text
        read = await client.get(f"{CHECKS}/runs/{run['id']}", headers=editor)
        denied = [
            (await client.get(f"{CHECKS}/runs/{run['id']}", headers=who)).status_code
            for who in (other, viewer)
        ]
    result = api_body(read)["result"]
    assert result["http_status_code"] == 200, result
    told = result["metrics"]["response"]
    assert told["headers"]["set-cookie"] == "session=abcSECRET"
    assert told["ssl_certificate"]["days_until_expiration"] == 5
    assert all(code in (403, 404) for code in denied), denied


async def test_a_json_checks_certificate_waits_for_the_window(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, 1)
    window = await open_window(db, checks=[scene.check.id])
    for ago in (40, 30, 20):
        await _report(scene, 0, ago, _new_agent(5))
    assert _details(wire) == []
    await close_window(db, window)
    await release_in(db)
    await _report(scene, 0, 0, _new_agent(5))
    assert _details(wire) == [(False, "SSL certificate expires in 5 days")]


async def test_what_a_webhook_is_sent_of_a_certificate(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, 1)
    await _report(scene, 0, 1, _new_agent(5))
    (_, context), *more = wire.got
    assert not more
    sent = json.dumps(WebhookNotificationProvider._build_payload(context), default=str)
    assert '"http_status_code": 200' in sent
    assert "expires in 5 days" in sent
    assert "SECRET" not in sent


@pytest.mark.parametrize(
    "days", [None, 5], ids=["control-no-certificate", "certificate"]
)
async def test_a_replayed_batch_of_json_results_costs_no_query_each(
    db: AsyncSession, days: float | None
) -> None:
    scene = await make_scene(db, check_type="json", interval_seconds=60)
    said = _new_agent(days)
    count = 2000
    now = utc_now()
    report = AgentReportRequest(
        agent_id=scene.agents[0].id,
        checks=[
            CheckResultCreate(
                timestamp=now - timedelta(seconds=30 * n),
                success=True,
                latency_ms=12.5,
                check_id=str(scene.check.id),
                display_name=scene.check.display_name,
                check_type="json",
                target="https://api.example.test/",
                **json.loads(json.dumps(said)),
            )
            for n in range(count)
        ],
    )
    asked: list[str] = []
    connection = (await db.connection()).sync_connection
    assert connection is not None

    def ran(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        asked.append(statement)

    event.listen(connection, "before_cursor_execute", ran)
    begun = time.monotonic()
    await CheckResultCoreService.process_agent_report(
        db, report, verified_key_hash=None
    )
    took = time.monotonic() - begun
    event.remove(connection, "before_cursor_execute", ran)
    assert len(asked) < count, (len(asked), took)
