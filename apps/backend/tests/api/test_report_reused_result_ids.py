"""A result whose id another result has costs that result, never its report.

The agent chooses a result's id, and the id with its time is the table's key: one
reused for another check at the same moment failed the whole report, which the agent
then sent again and again, its later results waiting behind it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.check_result_model import CheckResult
from app.services.core.agent_core_service import AgentCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


class _Reporter:
    """An approved agent with two checks, posting reports of its own."""

    def __init__(
        self, http: AsyncClient, db: AsyncSession, agent_id: UUID, key: str
    ) -> None:
        self._http, self._db, self._key = http, db, key
        self._agent_id = agent_id
        self.first = uuid4()
        self.second = uuid4()

    async def report(self, *results: tuple[UUID, UUID, datetime]) -> tuple[int, int]:
        """Send (check, result id, time) each; how many were taken and failed."""
        answer = await self._http.post(
            "/api/v1/agent/reports",
            json={
                "agent_id": str(self._agent_id),
                "checks": [_wire(*result) for result in results],
            },
            headers={"Authorization": f"Bearer {self._key}"},
        )
        assert answer.status_code == 202, answer.text
        body = api_body(answer)
        return body["results_processed"], body["results_failed"]

    async def stored(self) -> set[tuple[UUID, UUID, datetime]]:
        rows = await self._db.execute(
            select(CheckResult.check_id, CheckResult.id, CheckResult.timestamp)
        )
        return {(row.check_id, row.id, row.timestamp) for row in rows}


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


@pytest_asyncio.fixture
async def agent(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Reporter]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    row = make_agent(approval_status="pending")
    db.add(row)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, row.id, actor_is_admin=True)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        reporter = _Reporter(http, db, row.id, key)
        checks = [make_check(agent_id=row.id) for _ in range(2)]
        db.add_all(checks)
        await db.flush()
        reporter.first, reporter.second = checks[0].id, checks[1].id
        yield reporter


@pytest.mark.parametrize("reuse", ["check", "time"])
@pytest.mark.parametrize("where", ["stored", "same-report"])
async def test_a_reused_id_costs_its_own_result_alone(
    agent: _Reporter, reuse: str, where: str
) -> None:
    at = utc_now() - timedelta(minutes=1)
    own = (agent.first, uuid4(), at)
    reused = (
        (agent.second, own[1], at)
        if reuse == "check"
        else (agent.first, own[1], at + timedelta(seconds=30))
    )
    valid = (agent.second, uuid4(), at + timedelta(seconds=10))

    if where == "stored":
        assert await agent.report(own) == (1, 0)
        assert await agent.report(reused, valid) == (1, 1)
    else:
        assert await agent.report(own, reused, valid) == (2, 1)

    assert await agent.stored() == {own, valid}


async def test_a_report_sent_again_counts_no_failure(agent: _Reporter) -> None:
    """The server stored it and the answer was lost: the same ids, for the same runs."""
    at = utc_now() - timedelta(minutes=1)
    report = [(agent.first, uuid4(), at), (agent.second, uuid4(), at)]

    assert await agent.report(*report) == (2, 0)
    assert await agent.report(*report) == (2, 0)
    assert await agent.report(*report, report[0]) == (3, 0)

    assert await agent.stored() == set(report)
