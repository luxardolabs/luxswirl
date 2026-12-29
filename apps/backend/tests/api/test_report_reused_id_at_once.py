"""Two reports that use one result id at the same moment cost one result, never a report.

Neither sees the other's row until it commits, so what each finds stored cannot tell.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.crud.check_result_crud import CheckResultCRUD
from app.main import app
from app.models.check_result_model import CheckResult
from app.services.core.agent_core_service import AgentCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select

pytestmark = pytest.mark.integration


def _wire(check_id: UUID, result_id: UUID, at: datetime) -> dict[str, Any]:
    return {
        "check_id": str(check_id),
        "result_id": str(result_id),
        "display_name": "probe",
        "check_type": "http",
        "target": "https://example.com",
        "timestamp": at.isoformat(),
        "success": True,
        "latency_ms": 5.0,
    }


@pytest.mark.parametrize("reuse", ["another-check", "the-same-run"])
async def test_one_id_in_two_reports_at_once(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, reuse: str
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with worker_db() as s:
        agent = make_agent(approval_status="pending")
        s.add(agent)
        await s.flush()
        _, key = await AgentCoreService.approve_agent(s, agent.id, actor_is_admin=True)
        checks = [make_check(agent_id=agent.id) for _ in range(2)]
        s.add_all(checks)
        await s.commit()
        agent_id, first, second = agent.id, checks[0].id, checks[1].id

    # Both have looked for the ids they carry before either stores a result.
    both_looked = asyncio.Barrier(2)
    look = CheckResultCRUD.runs_of_ids
    looks = 0

    async def together(*args: Any) -> Any:
        nonlocal looks
        found = await look(*args)
        looks += 1
        if looks <= 2:
            async with asyncio.timeout(60):
                await both_looked.wait()
        return found

    monkeypatch.setattr(CheckResultCRUD, "runs_of_ids", staticmethod(together))
    at = utc_now() - timedelta(minutes=1)
    shared = uuid4()
    other = second if reuse == "another-check" else first

    async def report(client: AsyncClient, check_id: UUID, valid: UUID) -> Response:
        results = [
            _wire(check_id, shared, at),
            _wire(
                check_id, valid, at + timedelta(seconds=5 if check_id == first else 9)
            ),
        ]
        return await client.post(
            "/api/v1/agent/reports",
            json={"agent_id": str(agent_id), "checks": results},
            headers={"Authorization": f"Bearer {key}"},
        )

    own, others = uuid4(), uuid4()
    if reuse == "the-same-run":
        others = own  # the report sent again while the first is still being stored
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        answers = await asyncio.gather(
            report(client, first, own), report(client, other, others)
        )

    assert [a.status_code for a in answers] == [202, 202], [a.text for a in answers]
    bodies = [api_body(answer) for answer in answers]
    counts = sorted((b["results_processed"], b["results_failed"]) for b in bodies)
    async with worker_db() as s:
        stored = sorted(await s.scalars(select(CheckResult.id)))
    if reuse == "another-check":
        assert counts == [(1, 1), (2, 0)]
        assert stored == sorted([shared, own, others])
    else:
        assert counts == [(2, 0), (2, 0)]
        assert stored == sorted([shared, own])
