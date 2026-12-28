"""Where a json check's answer is shown, as an http check's is: its status in the metrics,
and to a viewer no header; and what a snooze does to its certificate's warning."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.core.datetime_utils import utc_now
from app.models.enum_model import UserRole
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.admin_check_result_core_service import (
    AdminCheckResultCoreService,
)
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    registry,
)
from app.services.views.status_pages_view_service import public_renders
from fixtures.alert_scene import FIRST, Wire, make_scene, open_wire
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.outbox import deliver_in
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from test_check_panel_viewer_masked import _panel, client

pytestmark = pytest.mark.integration
__all__ = ["client"]

KINDS = pytest.mark.parametrize("kind", ["http", "json"])
METRICS = json.dumps(
    {
        "response": {
            "status_code": 503,
            "headers": {"set-cookie": "session=abcSECRET", "x-internal": "nodeSECRET"},
            "latency_ms": 12.5,
            "response_size": 13,
            "ssl_certificate": {
                "expiration_date": "Jan 01 00:00:00 2099 GMT",
                "valid_from": "Jan 01 00:00:00 2026 GMT",
                "issuer": "Example CA",
                "subject": "api.example.test",
            },
        }
    }
)


@KINDS
async def test_a_status_code_has_a_series(db: AsyncSession, kind: str) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type=kind, target="https://a.test")
    db.add(check)
    await db.flush()
    result = make_check_result(
        check_id=check.id, agent_id=agent.id, http_status_code=503
    )
    MetricsCollectorCoreService.update_check_result(result, check, agent)
    codes = [
        sample.labels["code"]
        for family in registry.collect()
        for sample in family.samples
        if sample.name == "luxswirl_check_http_status_code"
        and sample.labels.get("check") == check.display_name
    ]
    assert codes == ["503"]


@KINDS
async def test_of_the_metrics_a_viewer_reads_the_certificate_alone(
    db: AsyncSession, kind: str
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type=kind, target="https://a.test")
    db.add(check)
    await db.flush()
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=False,
            timestamp=utc_now(),
            http_status_code=503,
            http_response_time_ms=12.5,
            metrics=METRICS,
        )
    )
    await db.flush()
    page = await AdminCheckResultCoreService.list_results(
        db, UserRole.VIEWER, check.id, since=None, until=None, page=1, per_page=5
    )
    read = page.items[0]
    assert set((read.metrics or {})["response"]) == {"ssl_certificate"}
    assert (read.http_status_code, read.http_response_time_ms) == (503, 12.5)


@KINDS
async def test_the_panel_shows_a_viewer_no_header(
    client: AsyncClient, db: AsyncSession, kind: str
) -> None:
    public_renders.clear()
    panel = await _panel(client, db, kind, "viewer", METRICS)
    assert "Example CA" in panel
    assert not re.search("abcSECRET|nodeSECRET", panel)


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def test_a_snooze_puts_a_certificates_warning_off_and_no_more(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(
        db,
        check_type="json",
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": {"days_thresholds": [30]},
        },
    )
    ends = utc_now() + timedelta(days=5, hours=1)
    metrics = json.loads(METRICS)
    metrics["response"]["ssl_certificate"]["expiration_date"] = ends.strftime(
        "%b %d %H:%M:%S %Y GMT"
    )

    async def report(ago: int) -> None:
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
                        check_type="json",
                        target="https://api.example.test/",
                        http_status_code=200,
                        metrics=json.loads(json.dumps(metrics)),
                    )
                ],
            ),
            verified_key_hash=None,
        )
        await deliver_in(db)

    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 1440)
    await report(3)
    assert [c.detail for at, c in wire.got if at == FIRST] == [], "control: snoozed"
    # A day later at most, the snooze is over.
    await AlertCoreService.unsnooze_alert_check(db, scene.alert.id, scene.check.id)
    await report(2)
    assert [c.detail for at, c in wire.got if at == FIRST] == [
        "SSL certificate expires in 5 days"
    ]
