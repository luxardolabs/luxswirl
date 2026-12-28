"""A json check's result carries its target's certificate as an http check's does: an alert
limited to those two types tells of it once, and a viewer reads the certificate alone."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.enum_model import UserRole
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.admin_check_result_core_service import (
    AdminCheckResultCoreService,
)
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import FIRST, Wire, make_scene, open_wire
from fixtures.outbox import deliver_in
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


def _metrics(days: int) -> dict[str, Any]:
    """As the agent writes them (apps/agent/app/checks/_answered.py)."""
    ends = utc_now() + timedelta(days=days, hours=1)
    return {
        "response": {
            "status_code": 200,
            "headers": {"set-cookie": "session=abc"},
            "latency_ms": 12.5,
            "response_size": 13,
            "ssl_certificate": {
                "expiration_date": ends.strftime("%b %d %H:%M:%S %Y GMT"),
                "valid_from": "Jan 01 00:00:00 2026 GMT",
                "issuer": "Example CA",
                "subject": "api.example.test",
            },
        }
    }


@pytest.mark.parametrize("check_type", ["http", "json"])
async def test_an_alert_for_http_and_json_tells_of_the_certificate_once(
    db: AsyncSession, wire: Wire, check_type: str
) -> None:
    scene = await make_scene(
        db,
        check_type=check_type,
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": {
                "days_thresholds": [30],
                "check_filters": {"check_types": ["http", "json"]},
            },
            "is_global": True,
        },
    )
    for ago in (3, 2, 1):
        await CheckResultCoreService.process_agent_report(
            db,
            AgentReportRequest(
                agent_id=scene.agents[0].id,
                checks=[
                    CheckResultCreate(
                        timestamp=utc_now() - timedelta(minutes=ago),
                        success=True,
                        latency_ms=12.5,
                        check_id=str(scene.check.id),
                        display_name=scene.check.display_name,
                        check_type=check_type,
                        target="https://api.example.test/",
                        http_status_code=200,
                        metrics=_metrics(5),
                    )
                ],
            ),
            verified_key_hash=None,
        )
        await deliver_in(db)

    told = [c.detail for at, c in wire.got if at == FIRST]
    assert told == ["SSL certificate expires in 5 days"]

    page = await AdminCheckResultCoreService.list_results(
        db, UserRole.VIEWER, scene.check.id, since=None, until=None, page=1, per_page=5
    )
    shown = json.dumps(page.items[0].metrics)
    assert "Example CA" in shown
    assert "session=abc" not in shown
