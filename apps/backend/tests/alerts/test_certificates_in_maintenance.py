"""A certificate alert on a check two agents run, beside a maintenance window: nothing is
sent while one covers what is to be told, and after it each certificate still near its
expiry is told of once, and their one end once both agents see a safe one. An end is told
of a warning that reached somebody, and of no other."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
)
from fixtures.alert_scene import FIRST, Scene, Wire, make_scene, open_wire
from fixtures.factories import make_check_result
from fixtures.maintenance import close_window, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _scene(db: AsyncSession) -> Scene:
    return await make_scene(
        db,
        agents=2,
        mode="replicate",
        # Neither agent is silent between two results of the tests.
        interval_seconds=3600,
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": {"days_thresholds": [30, 7]},
            "notify_on_recovery": True,
        },
    )


async def _sees(scene: Scene, who: Agent, ago: float, days: int) -> None:
    """`who` saw, `ago` minutes ago, a certificate with `days` left."""
    now = utc_now()
    result = make_check_result(
        check_id=scene.check.id,
        agent_id=who.id,
        timestamp=now - timedelta(minutes=ago),
        success=True,
        latency_ms=5.0,
        metrics=json.dumps(
            {"response": {"ssl_certificate": {"days_until_expiration": days}}}
        ),
    )
    scene.db.add(result)
    await scene.db.flush()
    cover = await MaintenanceCoverCoreService.cover(
        scene.db, [now, result.timestamp], [scene.check.id], {who.id}
    )
    await AlertEvaluationCoreService.evaluate_check_result(
        scene.db, result, cover=cover
    )
    await deliver_in(scene.db)


def _said(wire: Wire) -> list[str]:
    return [
        ("up " if context.is_recovery else "")
        + (context.detail or "").removeprefix("SSL certificate expires in ")
        for _, context in wire.got
    ]


async def test_certificates_that_near_their_expiry_inside_are_each_told_after(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    one, other = scene.agents
    window = await open_window(db, checks=[scene.check.id])
    for ago in (40, 20):
        await _sees(scene, one, ago, 5)
        await _sees(scene, other, ago - 1, 25)
    assert wire.got == []

    await close_window(db, window)
    await release_in(db)
    assert _said(wire) == ["5 days", "25 days"]

    for who, days in ((one, 5), (other, 90), (one, 90), (other, 90)):
        await _sees(scene, who, 0, days)
    assert _said(wire) == ["5 days", "25 days", "up 90 days"]


@pytest.mark.parametrize("told_before", [False, True])
async def test_a_renewal_inside_is_told_after_when_its_warning_was(
    db: AsyncSession, wire: Wire, told_before: bool
) -> None:
    scene = await _scene(db)
    one, other = scene.agents
    if told_before:
        await _sees(scene, one, 90, 5)
        await _sees(scene, other, 89, 90)
    before = ["5 days"] if told_before else []
    window = await open_window(db, checks=[scene.check.id])
    if not told_before:
        await _sees(scene, one, 45, 5)
    # The renewal reaches one edge, then the other.
    for ago, days in ((40, 5), (20, 90)):
        await _sees(scene, other, ago, 90)
        await _sees(scene, one, ago - 1, days)
    assert _said(wire) == before

    await close_window(db, window)
    await release_in(db)
    assert _said(wire) == [*before, *(["up 90 days"] if told_before else [])]


async def test_a_window_over_one_agent_holds_its_certificate_and_the_end_alone(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    covered, other = scene.agents
    await _sees(scene, other, 50, 25)
    window = await open_window(db, agents=[covered.id], since=45)
    await _sees(scene, covered, 40, 5)
    await _sees(scene, other, 39, 2)
    assert _said(wire) == ["25 days", "2 days"]

    # Renewed where the window is not: the covered agent still sees an old one.
    await _sees(scene, other, 20, 90)
    assert _said(wire) == ["25 days", "2 days"]

    await close_window(db, window)
    await release_in(db)
    assert _said(wire) == ["25 days", "2 days", "5 days"]
    await _sees(scene, covered, 0, 90)
    assert _said(wire) == ["25 days", "2 days", "5 days", "up 90 days"]


@pytest.mark.parametrize("reached", [False, True])
async def test_the_end_is_told_when_the_warning_of_either_certificate_reached_somebody(
    db: AsyncSession, wire: Wire, reached: bool
) -> None:
    scene = await _scene(db)
    one, other = scene.agents
    if not reached:
        scene.provider.is_enabled = False
        await db.flush()
    await _sees(scene, one, 50, 5)
    scene.provider.is_enabled = False
    await db.flush()
    await _sees(scene, other, 49, 25)
    scene.provider.is_enabled = True
    await db.flush()
    await _sees(scene, one, 20, 90)
    await _sees(scene, other, 19, 90)

    assert _said(wire) == (["5 days", "up 90 days"] if reached else [])


async def test_a_warning_put_off_and_renewed_within_its_band_is_told_once(
    db: AsyncSession, wire: Wire
) -> None:
    """It could not be delivered before the window opened, and tells after it of the
    certificate there is then."""
    scene = await _scene(db)
    one, other = scene.agents
    wire.dead.add(FIRST)
    await _sees(scene, one, 65, 10)
    wire.dead.clear()
    window = await open_window(db, checks=[scene.check.id])
    await deliver_in(db, now=utc_now() + timedelta(minutes=1))
    await _sees(scene, one, 40, 28)
    await _sees(scene, other, 39, 90)
    assert wire.got == []

    await close_window(db, window)
    await release_in(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told() == ["down"]
    await _sees(scene, one, 0, 90)
    assert wire.told() == ["down", "up"]
