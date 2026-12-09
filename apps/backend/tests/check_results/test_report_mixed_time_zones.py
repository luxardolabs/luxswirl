"""A report whose results carry both zoned and unzoned timestamps (an unzoned
one is UTC) is stored like any other, its results queued for the alert
decision worker in one form.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.services.core.agent_core_service import AgentCoreService
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_check,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

REPORTS = "/api/v1/agent/reports"


@pytest_asyncio.fixture
async def client(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def _agent_with_alerted_check(db: AsyncSession) -> tuple[UUID, str, UUID]:
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    check = make_check(agent_id=agent.id, display_name="a3-probe")
    alert = make_alert()
    db.add_all([check, alert])
    await db.flush()
    db.add(make_alert_check_mapping(alert_id=alert.id, check_id=check.id))
    await db.flush()
    return agent.id, key, check.id


def _result(check_id: UUID, stamp: str) -> dict[str, Any]:
    return {
        "check_id": str(check_id),
        "display_name": "a3-probe",
        "check_type": "ping",
        "target": "192.0.2.10",
        "timestamp": stamp,
        "success": True,
        "latency_ms": 5.0,
    }


async def test_control_zoned_timestamps_are_stored(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent_id, key, check_id = await _agent_with_alerted_check(db)
    now = utc_now()
    resp = await client.post(
        REPORTS,
        json={
            "agent_id": str(agent_id),
            "checks": [
                _result(check_id, (now - timedelta(seconds=2)).isoformat()),
                _result(check_id, (now - timedelta(seconds=1)).isoformat()),
            ],
        },
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 202, resp.text
    assert api_body(resp)["results_processed"] == 2


async def test_unzoned_and_zoned_timestamps_in_one_report_are_stored(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent_id, key, check_id = await _agent_with_alerted_check(db)
    now = utc_now()
    unzoned = (now - timedelta(seconds=2)).replace(tzinfo=None).isoformat()
    zoned = (now - timedelta(seconds=1)).isoformat()
    resp = await client.post(
        REPORTS,
        json={
            "agent_id": str(agent_id),
            "checks": [_result(check_id, unzoned), _result(check_id, zoned)],
        },
        headers={"Authorization": f"Bearer {key}"},
    )
    # Each result is valid alone; the report must not fail on comparing them.
    assert resp.status_code == 202, resp.text
    assert api_body(resp)["results_processed"] == 2
