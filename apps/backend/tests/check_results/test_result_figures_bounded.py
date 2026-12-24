"""A result's latency is a finite time, so one agent never spoils the aggregates
every check's uptime is counted from; and a job's result holds only numbers JSON
can carry."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.crud.database_maintenance_crud import DatabaseMaintenanceCRUD
from app.main import app
from app.models.check_result_model import CheckResult
from app.models.job_model import Job
from app.schemas.check_result_schema import MAX_LATENCY_MS
from app.services.core.agent_core_service import AgentCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_check_result
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://test") as c:
        yield c


async def _active(db: AsyncSession) -> tuple[Any, dict[str, str]]:
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    return agent.id, {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


async def _post(
    client: AsyncClient, path: str, headers: dict[str, str], body: str
) -> Response:
    return await client.post(f"/api/v1/agent{path}", content=body, headers=headers)


@pytest.mark.parametrize("field", ["latency_ms", "http_response_time_ms"])
@pytest.mark.parametrize("figure", ["1e999", "1e308", "NaN"])
async def test_a_latency_no_check_can_take_is_refused_alone(
    client: AsyncClient, db: AsyncSession, field: str, figure: str
) -> None:
    agent_id, headers = await _active(db)
    check = make_check(agent_id=agent_id)
    db.add(check)
    await db.flush()
    now = utc_now()
    results = ", ".join(
        f'{{"check_id": "{check.id}", "display_name": "d", "check_type": "ping",'
        f' "target": "127.0.0.1", "success": true, "{field}": {value},'
        f' "timestamp": "{(now - timedelta(seconds=age)).isoformat()}"}}'
        for age, value in ((2, figure), (1, "12.5"))
    )
    sent = await _post(
        client,
        "/reports",
        headers,
        f'{{"agent_id": "{agent_id}", "checks": [{results}]}}',
    )
    assert sent.status_code == 202, sent.text
    body = api_body(sent)
    assert (body["results_processed"], body["results_failed"]) == (1, 1)


async def test_a_reports_metrics_are_kept_as_sent(
    client: AsyncClient, db: AsyncSession
) -> None:
    """A figure in `metrics` that is not finite costs no result."""
    agent_id, headers = await _active(db)
    check = make_check(agent_id=agent_id, check_type="dns", target="example.com")
    db.add(check)
    await db.flush()
    sent = await _post(
        client,
        "/reports",
        headers,
        f'{{"agent_id": "{agent_id}", "checks": [{{"check_id": "{check.id}",'
        ' "display_name": "d", "check_type": "dns", "target": "example.com",'
        f' "timestamp": "{utc_now().isoformat()}", "success": true,'
        ' "metrics": {"dns": {"ttl": NaN}}}]}',
    )
    assert api_body(sent)["results_processed"] == 1
    stored = await db.scalar(
        select(func.count())
        .select_from(CheckResult)
        .where(CheckResult.check_id == check.id)
    )
    assert stored == 1


async def test_the_largest_latency_leaves_every_checks_aggregate_whole(
    worker_db: Any,
) -> None:
    hour = utc_now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=5)
    async with worker_db() as db:
        agent = make_agent()
        db.add(agent)
        await db.flush()
        slow, healthy = make_check(agent_id=agent.id), make_check(agent_id=agent.id)
        db.add_all([slow, healthy])
        await db.flush()
        for check, latency in ((slow, MAX_LATENCY_MS), (healthy, 5.0)):
            db.add_all(
                make_check_result(
                    check_id=check.id,
                    agent_id=agent.id,
                    timestamp=hour + timedelta(minutes=n),
                    latency_ms=latency,
                )
                for n in range(3)
            )
        healthy_id = healthy.id
        await db.commit()
    await DatabaseMaintenanceCRUD.refresh_continuous_aggregate("check_results_hourly")
    async with worker_db() as db:
        counted = await db.scalar(
            text(
                "SELECT coalesce(sum(check_count), 0) FROM check_results_hourly "
                "WHERE check_id = :check"
            ),
            {"check": healthy_id},
        )
    assert counted == 3


@pytest.mark.parametrize(
    ("figure", "status"), [("1.5", 200), ("1e999", 422), ("NaN", 422)]
)
async def test_a_job_result_holds_only_numbers_json_can_carry(
    client: AsyncClient, db: AsyncSession, figure: str, status: int
) -> None:
    agent_id, headers = await _active(db)
    job = Job(
        job_type="network_scan",
        agent_id=agent_id,
        status="running",
        params={"subnet": "10.0.0.0/30"},
    )
    db.add(job)
    await db.flush()
    sent = await _post(
        client,
        f"/jobs/{job.id}/results",
        headers,
        '{"status": "completed", "result": {"discovered_hosts": [],'
        f' "scan_duration_seconds": {figure}}}}}',
    )
    assert sent.status_code == status, sent.text
    json.loads(sent.text, parse_constant=lambda name: pytest.fail(name))
