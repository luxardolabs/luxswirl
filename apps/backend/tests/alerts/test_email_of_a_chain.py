"""What a chain of dependencies mails: a check three levels under one that is down
says nothing, whatever its alert would say of it, and the one on top says it once."""

from __future__ import annotations

from typing import Any

import pytest
from app.models.check_model import Check
from fixtures.alert_inbox import OVER, STATUS, Inbox, certificate, inbox
from fixtures.factories import make_agent, make_alert_check_mapping, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LEVELS = ("hypervisor", "vm", "service")


async def _under(db: AsyncSession, box: Inbox) -> dict[str, Check]:
    """The checks under the inbox's own, each on the one before; the last, which the
    alert covers too, is run by two agents."""
    second = make_agent()
    db.add(second)
    await db.flush()
    box.scene.agents.append(second)
    checks = {"switch": box.scene.check}
    above = box.scene.check
    for name in LEVELS:
        shared: dict[str, Any] = (
            {
                "assignment_mode": "replicate",
                "agent_selector": {
                    "agent_ids": [a.agent_name for a in box.scene.agents]
                },
            }
            if name == "service"
            else {}
        )
        above = make_check(
            agent_id=box.scene.agents[0].id,
            display_name=name,
            depends_on_check_id=above.id,
            **shared,
        )
        db.add(above)
        await db.flush()
        checks[name] = above
    db.add(make_alert_check_mapping(alert_id=box.scene.alert.id, check_id=above.id))
    await db.flush()
    return checks


async def _service(
    box: Inbox, checks: dict[str, Check], minute: int, ok: bool, **result: Any
) -> None:
    """Both agents that run the service report of it."""
    switch, agents = box.scene.check, box.scene.agents
    box.scene.check = checks["service"]
    try:
        for agent in (agents[0], agents[1]):
            box.scene.agents = [agent]
            await box.report(minute, ok, **result)
    finally:
        box.scene.check, box.scene.agents = switch, agents


async def test_the_top_down_is_one_mail_and_a_service_left_down_the_next(
    db: AsyncSession,
) -> None:
    async with inbox(db, "status_change", STATUS, display_name="switch") as box:
        checks = await _under(db, box)
        await box.report(0, True)
        await _service(box, checks, 0, True)

        await box.report(1, False, error="Connection timeout")
        await _service(box, checks, 1, False, error="No route to host")
        await _service(box, checks, 2, False, error="No route to host")
        assert box.subjects == ["🔴 DOWN: switch - Connection timeout"]

        await box.report(3, True)
        await _service(box, checks, 4, False, error="HTTP 503")
        await _service(box, checks, 5, True)
        assert box.subjects[1:] == [
            "✅ UP: switch",
            "🔴 DOWN: service - HTTP 503",
            "✅ UP: service",
        ]


@pytest.mark.parametrize(
    ("trigger", "config", "wrong", "subject"),
    [
        ("threshold", OVER, {"latency_ms": 2300}, "⚠️ SLOW: service - 2,300 ms"),
        (
            "ssl_cert_expiry",
            {"days_thresholds": [30]},
            {"metrics": certificate(5)},
            "⚠️ CERTIFICATE: service - expires in 5 days",
        ),
    ],
)
async def test_other_news_of_a_service_waits_for_the_top_too(
    db: AsyncSession, trigger: str, config: dict[str, Any], wrong: Any, subject: str
) -> None:
    """A slow answer and an old certificate come from a check that succeeded, and are
    held the same while the switch, three levels up, is down."""
    async with inbox(db, trigger, config, display_name="switch") as box:
        checks = await _under(db, box)
        # Down, and nothing this trigger speaks of.
        await box.report(0, False, error="Connection timeout")
        told_of_the_switch = box.subjects

        await _service(box, checks, 1, True, **wrong)
        assert box.subjects == told_of_the_switch

        await box.report(2, True, latency_ms=5)
        told_of_the_switch = box.subjects
        await _service(box, checks, 3, True, **wrong)
        assert box.subjects == [*told_of_the_switch, subject]
