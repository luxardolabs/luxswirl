"""An SSL expiry alert on a check several agents run: each certificate near its expiry
is told of once in each band, whichever agents see it, and one end once every reporting
agent sees a safe certificate.

An agent that stopped reporting holds nothing back, and a warning that follows an end
never told is not taken for a repeat of the one before it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from app.core.certificate import CertificateWarning, read_warning
from app.core.datetime_utils import utc_now
from app.core.ssl_expiry import ssl_expiry_fields
from app.models.enum_model import AgentApprovalStatus, AssignmentMode
from app.models.notification_log_model import NotificationLog
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from fixtures.alert_scene import FIRST, Scene, Wire, make_scene, open_wire
from fixtures.factories import make_check_result
from fixtures.outbox import deliver_in
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BANDS = {"days_thresholds": [30, 14, 7]}
START = utc_now() - timedelta(days=2)
EXPIRED: dict[str, Any] = {"success": False, "error_kind": "tls_error"}
REFUSED: dict[str, Any] = {"success": False, "error_kind": "connection_refused"}


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _scene(
    db: AsyncSession, *, agents: int = 2, interval: int = 60, **alert: Any
) -> Scene:
    return await make_scene(
        db,
        interval_seconds=interval,
        agents=agents,
        mode="replicate",
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": BANDS,
            "notify_on_recovery": True,
            **alert,
        },
    )


async def _sees(
    scene: Scene,
    minute: float,
    who: int,
    days: object = None,
    *,
    certificate: dict[str, Any] | None = None,
    **result: Any,
) -> None:
    """Agent `who` reports a certificate with `days` left; none when `days` is None."""
    seen = {} if days is None else {"days_until_expiration": days}
    stored = make_check_result(
        check_id=scene.check.id,
        agent_id=scene.agents[who].id,
        timestamp=START + timedelta(minutes=minute),
        metrics=json.dumps(
            {"response": {"ssl_certificate": {**seen, **(certificate or {})}}}
        ),
        **{"success": True, **result},
    )
    scene.db.add(stored)
    await scene.db.flush()
    await AlertEvaluationCoreService.evaluate_check_result(scene.db, stored)
    await deliver_in(scene.db)


def _details(wire: Wire) -> list[str]:
    return [context.detail or "" for _, context in wire.got]


# ── one warning a certificate, in each band ──────────────────────────────────


async def test_two_certificates_seen_by_turns_are_a_warning_each(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    for minute in range(0, 8, 2):
        await _sees(scene, minute, 0, 5)
        await _sees(scene, minute + 1, 1, 25)

    assert _details(wire) == [
        "SSL certificate expires in 5 days",
        "SSL certificate expires in 25 days",
    ]


async def test_a_tighter_band_any_agent_reaches_is_told_once(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    seen = [(0, 25), (1, 90), (0, 13), (1, 90), (0, 13), (1, 90), (0, 6), (1, 90)]
    for minute, (who, days) in enumerate(seen):
        await _sees(scene, minute, who, days)

    assert _details(wire) == [
        f"SSL certificate expires in {days} days" for days in (25, 13, 6)
    ]


async def test_an_unreadable_expiry_beside_a_safe_certificate_is_told_once(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    for minute in range(0, 6, 2):
        await _sees(scene, minute, 0, "soon")
        await _sees(scene, minute + 1, 1, 90)
    assert wire.told() == ["down"]

    await _sees(scene, 6, 0, 90)

    assert wire.told() == ["down", "up"]


# ── its end ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("recovers", [True, False])
async def test_an_agent_that_stopped_holds_no_end_back(
    db: AsyncSession, wire: Wire, recovers: bool
) -> None:
    """The agent that saw the old certificate stops: the end waits until it counts as
    silent, and the next certificate to expire is warned of."""
    scene = await _scene(db, notify_on_recovery=recovers)
    await _sees(scene, 0, 0, 25)
    await _sees(scene, 1, 1, 90)
    assert wire.told() == ["down"]

    await _sees(scene, 10, 1, 90)
    assert wire.told() == (["down", "up"] if recovers else ["down"])

    await _sees(scene, 11, 1, 29)
    assert wire.told()[-1] == "down"
    assert len(wire.told()) == (3 if recovers else 2)


@pytest.mark.parametrize("recovers", [True, False])
async def test_a_warning_after_an_end_that_was_never_told_is_told(
    db: AsyncSession, wire: Wire, recovers: bool
) -> None:
    """The end was held back, and nothing reported between then and the next
    certificate to expire: that is another certificate, not the one warned of."""
    scene = await _scene(db, notify_on_recovery=recovers)
    await _sees(scene, 0, 0, 25)
    await _sees(scene, 1, 1, 90)
    await _sees(scene, 1000, 1, 29)
    await _sees(scene, 1001, 1, 29)

    assert _details(wire) == [
        "SSL certificate expires in 25 days",
        "SSL certificate expires in 29 days",
    ]


async def test_a_short_lived_certificate_renewed_within_its_band_is_one_warning(
    db: AsyncSession, wire: Wire
) -> None:
    """One never safe by the alert's days is the same state however often renewed."""
    scene = await _scene(db, agents=1)
    for minute, days in enumerate([5, 3, 6, 4, 6]):
        await _sees(scene, minute, 0, days)

    assert wire.told() == ["down"]


@pytest.mark.parametrize("failure", [EXPIRED, REFUSED])
async def test_an_agent_whose_check_fails_holds_the_end_until_it_passes(
    db: AsyncSession, wire: Wire, failure: dict[str, Any]
) -> None:
    """It sees no safe certificate: its edge may be serving the expired one."""
    scene = await _scene(db)
    await _sees(scene, 0, 0, 1)
    await _sees(scene, 1, 1, 90)
    for minute in range(2, 16):
        await _sees(scene, minute, 0, **failure)
        await _sees(scene, minute + 0.5, 1, 90)
    assert wire.told() == ["down"]

    await _sees(scene, 16, 0, 90)

    assert wire.told() == ["down", "up"]


async def test_a_certificate_read_that_ran_out_of_time_ends_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    for minute in range(0, 12, 3):
        await _sees(scene, minute, 0, 20)
        await _sees(scene, minute + 1, 0)
        await _sees(scene, minute + 2, 1, 90)

    assert wire.told() == ["down"]


async def test_an_agent_that_never_reads_a_certificate_holds_no_end_back(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    for minute, days in ((0, 20), (2, 90)):
        await _sees(scene, minute, 0)
        await _sees(scene, minute + 1, 1, days)

    assert wire.told() == ["down", "up"]


async def test_an_agent_taken_off_the_check_holds_no_end_back(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    await _sees(scene, 0, 0, 20)
    await _sees(scene, 1, 1, 90)
    scene.agents[0].approval_status = AgentApprovalStatus.DISABLED
    await db.flush()
    await _sees(scene, 2, 1, 90)

    assert wire.told() == ["down", "up"]


async def test_the_end_waits_for_an_agent_whose_results_are_still_to_come(
    db: AsyncSession, wire: Wire
) -> None:
    """An agent with results waiting to be decided speaks for nothing yet."""
    scene = await _scene(db)
    await _sees(scene, 0, 0, 20)
    at: datetime = START + timedelta(minutes=10)
    result = make_check_result(
        check_id=scene.check.id,
        agent_id=scene.agents[1].id,
        timestamp=at,
        success=True,
        metrics=json.dumps(
            {"response": {"ssl_certificate": {"days_until_expiration": 90}}}
        ),
    )
    db.add(result)
    await db.flush()

    await AlertEvaluationCoreService.evaluate_check_result(
        db, result, waiting={scene.agents[0].id}
    )
    await deliver_in(db)
    assert wire.told() == ["down"]

    await _sees(scene, 11, 1, 90)
    assert wire.told() == ["down", "up"]


async def test_the_end_is_recorded_once_with_recovery_off(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, notify_on_recovery=False)
    await _sees(scene, 0, 0, 20)
    for minute in range(10, 14):
        await _sees(scene, minute, 1, 90)

    states = (
        await db.execute(
            select(NotificationLog.notification_hash).order_by(NotificationLog.sent_at)
        )
    ).scalars()
    warned, ended = states
    assert warned is not None and warned.startswith("ssl:lte:30:")
    assert ended == "ssl:ok"


# ── a certificate behind the one told of ─────────────────────────────────────


ONE_BAND = {"days_thresholds": [30]}
DAY = 1440


async def test_a_certificate_that_nears_its_expiry_beside_a_worse_one_is_told(
    db: AsyncSession, wire: Wire
) -> None:
    """Both in the one band; the worse is renewed first."""
    scene = await _scene(db, interval=86_400, trigger_config=ONE_BAND)
    for day in range(16):
        await _sees(scene, day * DAY, 0, 25 - day if day < 10 else 100 - day)
        await _sees(scene, day * DAY + 1, 1, 35 - day)

    assert _details(wire) == [
        "SSL certificate expires in 25 days",
        "SSL certificate expires in 30 days",
    ]


async def test_two_in_one_band_from_the_start_are_each_told(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, trigger_config=ONE_BAND)
    for minute in range(0, 20, 2):
        await _sees(scene, minute, 0, 20 if minute < 10 else 365)
        await _sees(scene, minute + 1, 1, 28)

    assert _details(wire) == [
        "SSL certificate expires in 20 days",
        "SSL certificate expires in 28 days",
    ]


@pytest.mark.parametrize("failure", [EXPIRED, REFUSED])
async def test_a_failure_now_and_then_repeats_no_warning(
    db: AsyncSession, wire: Wire, failure: dict[str, Any]
) -> None:
    scene = await _scene(db)
    for minute in range(0, 16, 4):
        await _sees(scene, minute, 0, 5)
        await _sees(scene, minute + 1, 1, 25)
        await _sees(scene, minute + 2, 0, **failure)
        await _sees(scene, minute + 3, 1, 25)

    assert _details(wire) == [
        "SSL certificate expires in 5 days",
        "SSL certificate expires in 25 days",
    ]


async def test_the_worst_certificate_expiring_brings_no_other_warning(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    await _sees(scene, 0, 0, 0)
    await _sees(scene, 1, 1, 25)
    await _sees(scene, 2, 0, **EXPIRED)
    await _sees(scene, 3, 1, 25)

    assert _details(wire) == [
        "SSL certificate expires today",
        "SSL certificate expires in 25 days",
    ]


async def test_a_certificate_never_renewed_hides_none_of_anothers_bands(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, interval=86_400)
    for day in range(29):
        await _sees(scene, day * DAY, 0, 3 - day)
        await _sees(scene, day * DAY + 1, 1, 33 - day)

    assert _details(wire) == [
        f"SSL certificate expires in {days} days" for days in (3, 30, 14, 7)
    ]


@pytest.mark.parametrize("minutes", [2, 8])
async def test_a_site_down_for_every_agent_tells_no_false_end(
    db: AsyncSession, wire: Wire, minutes: int
) -> None:
    scene = await _scene(db)
    await _sees(scene, 0, 0, 20)
    await _sees(scene, 0.5, 1, 90)
    for minute in range(1, minutes):
        await _sees(scene, minute, 0, **REFUSED)
        await _sees(scene, minute + 0.5, 1, **REFUSED)
    await _sees(scene, minutes, 1, 90)
    await _sees(scene, minutes + 0.5, 0, 20)
    await _sees(scene, minutes + 1, 1, 90)

    assert wire.told() == ["down"]


@pytest.mark.parametrize("year", ["2001", "0001", "9999"])
async def test_an_expiry_far_off_is_still_resent(
    db: AsyncSession, wire: Wire, year: str
) -> None:
    scene = await _scene(db, agents=1, resend_interval_minutes=5)
    fields = ssl_expiry_fields(f"{year}-01-01", warning_days=30, critical_days=14)
    days = fields["days_until_expiration"]
    await _sees(scene, 0, 0, days)
    await scene.age_log(10)
    await _sees(scene, 10, 0, days)

    assert wire.told() == ([] if year == "9999" else ["down", "down"])


async def test_a_second_certificates_warning_that_reached_nobody_is_told_late(
    db: AsyncSession, wire: Wire
) -> None:
    """What became of the first certificate's warning says nothing of the second's."""
    scene = await _scene(db, trigger_config=ONE_BAND)
    await _sees(scene, 0, 0, 25)
    await _sees(scene, 1, 1, 90)
    scene.provider.is_enabled = False
    await db.flush()
    await _sees(scene, 1000, 1, 29)
    scene.provider.is_enabled = True
    await db.flush()
    await _sees(scene, 1001, 1, 29)

    assert _details(wire) == [
        "SSL certificate expires in 25 days",
        "SSL certificate expires in 29 days",
    ]


# ── each certificate once, however its agents come and go ────────────────────


@pytest.mark.parametrize("agents", [1, 2])
async def test_one_certificate_renewed_within_its_band_is_one_warning(
    db: AsyncSession, wire: Wire, agents: int
) -> None:
    """A ninety-day certificate and a ninety-day threshold: never safe."""
    scene = await _scene(db, agents=agents, trigger_config={"days_thresholds": [90]})
    for cycle in range(4):
        base = (cycle * 60 - 170) * DAY
        for minute, left in ((0, 89), (59 * DAY, 30), (60 * DAY - 1, 30)):
            for who in range(agents):
                await _sees(scene, base + minute + who * 0.5, who, left)

    assert wire.told() == ["down"]


async def test_each_edge_renewing_its_own_within_the_band_is_told_once_an_edge(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, interval=86_400, trigger_config=ONE_BAND)
    for day in range(24):
        for who in range(2):
            await _sees(scene, day * DAY + who, who, 6 - (day + 2 * who) % 4)

    assert _details(wire) == [
        "SSL certificate expires in 6 days",
        "SSL certificate expires in 4 days",
    ]


@pytest.mark.parametrize("moves", [False, True])
async def test_a_check_moved_at_a_renewal_within_the_band_is_one_warning(
    db: AsyncSession, wire: Wire, moves: bool
) -> None:
    scene = await _scene(db, interval=86_400, trigger_config=ONE_BAND)
    scene.check.assignment_mode = AssignmentMode.MANUAL
    for day in range(12):
        who = (day // 4) % 2 if moves else 0
        scene.check.agent_id = scene.agents[who].id
        await db.flush()
        await _sees(scene, day * DAY, who, 6 - day % 4)

    assert wire.told() == ["down"]


@pytest.mark.parametrize("failure", [EXPIRED, REFUSED])
async def test_an_edge_down_for_long_repeats_nothing(
    db: AsyncSession, wire: Wire, failure: dict[str, Any]
) -> None:
    scene = await _scene(db)
    await _sees(scene, 0, 0, 5)
    await _sees(scene, 0.5, 1, 25)
    for minute in range(1, 30):
        await _sees(scene, minute, 0, **failure)
        await _sees(scene, minute + 0.5, 1, 25)
    await _sees(scene, 30, 0, 5)
    await _sees(scene, 30.5, 1, 25)

    assert _details(wire) == [
        "SSL certificate expires in 5 days",
        "SSL certificate expires in 25 days",
    ]


async def test_an_agent_that_goes_and_comes_repeats_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    for minute in range(0, 24, 6):
        await _sees(scene, minute, 0, 5)
        for later in range(6):
            await _sees(scene, minute + later + 0.5, 1, 25)

    assert _details(wire) == [
        "SSL certificate expires in 5 days",
        "SSL certificate expires in 25 days",
    ]


async def test_one_told_of_before_a_worse_one_is_not_told_again(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    for minute, (who, days) in enumerate([(1, 25), (0, 5), (1, 25), (0, 365), (1, 25)]):
        await _sees(scene, minute, who, days)

    assert _details(wire) == [
        "SSL certificate expires in 25 days",
        "SSL certificate expires in 5 days",
    ]


async def test_a_certificate_is_told_of_while_another_agents_results_wait(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    await _sees(scene, 0, 0, 5)
    result = make_check_result(
        check_id=scene.check.id,
        agent_id=scene.agents[1].id,
        timestamp=START + timedelta(minutes=1),
        metrics=json.dumps(
            {"response": {"ssl_certificate": {"days_until_expiration": 25}}}
        ),
    )
    db.add(result)
    await db.flush()
    await AlertEvaluationCoreService.evaluate_check_result(
        db, result, waiting={scene.agents[0].id}
    )
    await deliver_in(db)

    assert _details(wire) == [
        "SSL certificate expires in 5 days",
        "SSL certificate expires in 25 days",
    ]


async def test_a_row_of_an_earlier_release_is_the_same_warning(
    db: AsyncSession, wire: Wire
) -> None:
    """It names no certificate: one in its band since is taken as the one it told of."""
    scene = await _scene(db, agents=1, trigger_config=ONE_BAND)
    await _sees(scene, 0, 0, 5)
    await db.execute(
        update(NotificationLog).values(
            notification_hash="ssl:lte:30",
            check_result_timestamp=START - timedelta(days=70),
        )
    )
    await _sees(scene, 1, 0, 5)

    assert wire.told() == ["down"]


async def test_a_certificates_own_date_is_what_it_is_known_by(
    db: AsyncSession, wire: Wire
) -> None:
    """The days left are counted by the server's clock, the result dated by its
    agent's: one three days slow still names the same certificate."""
    scene = await _scene(db, trigger_config=ONE_BAND)
    expires = (START + timedelta(days=20)).isoformat()
    for minute in range(3):
        for who, slow in ((0, 3 * DAY), (1, 0)):
            await _sees(
                scene, minute - slow, who, 20, certificate={"expiration_date": expires}
            )

    assert wire.told() == ["down"]


async def test_another_certificate_beside_a_row_of_an_earlier_release_is_told(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, interval=86_400, trigger_config=ONE_BAND)
    await _sees(scene, 0, 0, 20)
    await _sees(scene, 1, 1, 33)
    await db.execute(update(NotificationLog).values(notification_hash="ssl:lte:30"))
    for day in range(1, 20):
        await _sees(scene, day * DAY, 0, 20 - day)
        await _sees(scene, day * DAY + 1, 1, 33 - day)

    assert _details(wire) == [
        "SSL certificate expires in 20 days",
        "SSL certificate expires in 30 days",
    ]


# ── a certificate renewed within its band goes on under its warning ──────────


@pytest.mark.parametrize("renewed", [False, True])
@pytest.mark.parametrize("dead", [False, True], ids=["disabled", "failed"])
async def test_a_warning_that_reached_nobody_is_told_after_a_renewal_within_the_band(
    db: AsyncSession, wire: Wire, dead: bool, renewed: bool
) -> None:
    scene = await _scene(db, agents=1, trigger_config=ONE_BAND)
    if dead:
        wire.dead.add(FIRST)
    else:
        scene.provider.is_enabled = False
        await db.flush()
    await _sees(scene, 0, 0, 10)
    if dead:
        await db.execute(
            update(NotificationLog).values(status="failed", next_attempt_at=None)
        )
    if renewed:
        await _sees(scene, 1, 0, 28)
    assert wire.got == []
    await scene.age_log(120)
    wire.dead.clear()
    scene.provider.is_enabled = True
    await db.flush()
    for minute in range(2, 6):
        await _sees(scene, minute, 0, 28 if renewed else 10)

    days = 28 if renewed else 10
    assert _details(wire) == [f"SSL certificate expires in {days} days"]


async def test_renewals_within_the_band_put_no_reminder_off(
    db: AsyncSession, wire: Wire
) -> None:
    """Six-day certificates renewed every four days; a reminder every five."""
    scene = await _scene(
        db,
        agents=1,
        interval=86_400,
        trigger_config=ONE_BAND,
        resend_interval_minutes=5 * DAY,
    )
    for day in range(21):
        await _sees(scene, day * DAY, 0, 6 - day % 4)
        await scene.age_log(DAY)

    assert wire.told() == ["down"] * 5


async def test_a_warning_on_its_way_through_a_renewal_is_told_once(
    db: AsyncSession, wire: Wire
) -> None:
    """The alert is switched off and on meanwhile."""
    scene = await _scene(db, agents=1, trigger_config=ONE_BAND)
    wire.dead.add(FIRST)
    await _sees(scene, 0, 0, 10)
    await _sees(scene, 1, 0, 28)
    await AlertEvaluationCoreService.start_afresh(db, scene.alert)
    wire.dead.clear()
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.status == "retrying")
        .values(next_attempt_at=utc_now() - timedelta(minutes=1))
    )
    for minute in (2, 3):
        await _sees(scene, minute, 0, 28)

    assert wire.told() == ["down"]


def test_a_row_names_the_newest_certificates_it_stands_for() -> None:
    days = tuple(date(2027, 1, 1) + timedelta(days=4 * n) for n in range(9))
    recorded = CertificateWarning("ssl:lte:365", days).recorded()

    assert len(recorded) <= 64
    assert read_warning(recorded) == CertificateWarning("ssl:lte:365", days[-5:])
    assert read_warning("ssl:lte:30:soon") == CertificateWarning("ssl:lte:30")
