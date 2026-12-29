"""The log's purge keeps an outage that has ended apart from the next: a provider the
next has not reached is owed its first notice, and is told of no end it never heard the
start of. What went on longer than the log is kept is still the outage it was."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from app.core.alert_state import told_before
from app.core.datetime_utils import utc_now
from app.crud.alert_crud import AlertCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.enum_model import AlertTriggerType, PlatformProblemKind
from app.models.notification_log_model import NotificationLog
from app.models.platform_problem_model import PlatformProblem
from app.schemas.alert_schema import AlertUpdate
from app.services.core.alert_core_service import AlertCoreService
from fixtures.alert_scene import (
    FIRST,
    SECOND,
    Scene,
    Wire,
    make_scene,
    open_wire,
    refused,
    second_provider,
)
from fixtures.platform import make_platform, platform_alert
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LONG_AGO = 60 * 24 * 100
PURGED = pytest.mark.parametrize("purged", [False, True], ids=["whole", "purged"])


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _purge(db: AsyncSession) -> int:
    return await NotificationLogCRUD.delete_older_than(
        db, utc_now() - timedelta(days=90)
    )


async def _states(db: AsyncSession) -> list[str | None]:
    return list(
        await db.scalars(
            select(NotificationLog.notification_hash).order_by(
                NotificationLog.decision_seq
            )
        )
    )


async def _over_long_ago(scene: Scene, start: datetime) -> None:
    """An outage of a hundred days ago, told and ended."""
    await scene.fail(start, 0, 0)
    await scene.report(scene.agents[0], start + timedelta(minutes=1), True)
    await refused(scene.db)
    await scene.age_log(LONG_AGO)


def _start() -> datetime:
    return utc_now() - timedelta(minutes=50)


@pytest.mark.parametrize("why", ["switched_off", "refuses"])
@PURGED
async def test_todays_first_notice_is_owed_after_an_old_outage(
    db: AsyncSession, wire: Wire, purged: bool, why: str
) -> None:
    """The alert tells no recoveries, so the old outage's end reached nobody."""
    scene = await make_scene(db, alert={"notify_on_recovery": False})
    start = _start()
    await _over_long_ago(scene, start)
    scene.provider.is_enabled = why != "switched_off"
    if why == "refuses":
        wire.dead.add(FIRST)
    await scene.fail(start, 2, 2)
    await refused(db)
    if purged:
        assert await _purge(db) == 2
    scene.provider.is_enabled = True
    wire.dead.clear()
    await scene.age_log(61)
    await scene.fail(start, 3, 6)
    assert wire.told() == ["down", "down"]


@PURGED
async def test_no_end_is_told_of_an_outage_nobody_heard_of(
    db: AsyncSession, wire: Wire, purged: bool
) -> None:
    """The old outage was told and its end was not; today's reached nobody."""
    scene = await make_scene(db)
    start = _start()
    await scene.fail(start, 0, 0)
    wire.dead.add(FIRST)
    await scene.report(scene.agents[0], start + timedelta(minutes=1), True)
    await refused(db)
    await scene.age_log(LONG_AGO)
    await scene.fail(start, 2, 2)
    await refused(db)
    if purged:
        await _purge(db)
    wire.dead.clear()
    await scene.report(scene.agents[0], start + timedelta(minutes=3), True)
    assert wire.told() == ["down"]


@PURGED
async def test_the_one_of_two_providers_that_missed_todays_is_told(
    db: AsyncSession, wire: Wire, purged: bool
) -> None:
    scene = await make_scene(db)
    second = await second_provider(scene)
    start = _start()
    await scene.fail(start, 0, 0)
    wire.dead.add(SECOND)
    await scene.report(scene.agents[0], start + timedelta(minutes=1), True)
    await refused(db, second.id)
    await scene.age_log(LONG_AGO)
    await scene.fail(start, 2, 2)
    await refused(db, second.id)
    if purged:
        await _purge(db)
    wire.dead.clear()
    await scene.age_log(61)
    await scene.fail(start, 3, 4)
    assert wire.told(FIRST) == ["down", "up", "down"]
    assert wire.told(SECOND) == ["down", "down"]


@PURGED
async def test_a_provider_taken_off_and_put_back_was_not_told_of_todays(
    db: AsyncSession, wire: Wire, purged: bool
) -> None:
    """Off the alert as the old outage ended, so its own last word is that one."""
    scene = await make_scene(
        db, alert={"resend_interval_minutes": 60, "max_resends": 0}
    )
    second = await second_provider(scene)
    start = _start()
    await scene.fail(start, 0, 0)
    both = [scene.provider.id, second.id]
    await AlertCRUD.replace_provider_mappings(db, scene.alert.id, both[:1])
    await scene.report(scene.agents[0], start + timedelta(minutes=1), True)
    await scene.age_log(LONG_AGO)
    await scene.fail(start, 2, 2)
    if purged:
        await _purge(db)
    await AlertCRUD.replace_provider_mappings(db, scene.alert.id, both)
    await scene.age_log(61)
    await scene.fail(start, 3, 3)
    assert wire.told(FIRST) == ["down", "up", "down"]
    assert wire.told(SECOND) == ["down", "down"]


@PURGED
async def test_an_outage_under_both_names_of_its_trigger_is_one(
    db: AsyncSession, wire: Wire, purged: bool
) -> None:
    """Told as a status change's, reminded as a repeated failure's and refused since:
    the purge leaves it told, and its end is told."""
    scene = await make_scene(
        db, alert={"resend_interval_minutes": 60, "max_resends": 1}
    )
    second = await second_provider(scene)
    start = _start()
    await scene.fail(start, 0, 0)
    scene.alert.trigger_type = AlertTriggerType.REPEATED_FAILURE
    await db.flush()
    wire.dead.add(SECOND)
    await scene.age_log(61)
    await scene.fail(start, 1, 1)
    await refused(db, second.id)
    await scene.age_log(LONG_AGO)
    if purged:
        assert await _purge(db) == 0
    wire.dead.clear()
    await scene.fail(start, 2, 5)
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"] * 2, ["down"] * 2)
    await scene.report(scene.agents[0], start + timedelta(minutes=6), True)
    assert wire.told(FIRST)[2:] == wire.told(SECOND)[2:] == ["up"]


@PURGED
async def test_the_other_names_old_outage_is_not_todays(
    db: AsyncSession, wire: Wire, purged: bool
) -> None:
    scene = await make_scene(db, alert={"notify_on_recovery": False})
    start = _start()
    await _over_long_ago(scene, start)
    scene.alert.trigger_type = AlertTriggerType.REPEATED_FAILURE
    wire.dead.add(FIRST)
    await scene.fail(start, 2, 2)
    await refused(db)
    if purged:
        await _purge(db)
        assert await _states(db) == ["repeated_failure:down"]
    wire.dead.clear()
    await scene.age_log(61)
    await scene.fail(start, 3, 5)
    assert wire.told() == ["down", "down"]


@pytest.mark.parametrize("ends", [False, True], ids=["goes_on", "ended"])
@PURGED
async def test_an_alert_switched_on_again_during_a_long_outage(
    db: AsyncSession, wire: Wire, purged: bool, ends: bool
) -> None:
    """What it told before it was switched off stays told, so its end is told; and the
    notice it owes since is owed still."""
    scene = await make_scene(db)
    start = _start()
    await scene.fail(start, 0, 0)
    for on in (False, True):
        await AlertCoreService.update_alert(
            db, scene.alert.id, AlertUpdate(is_enabled=on)
        )
    if not ends:
        wire.dead.add(FIRST)
        await scene.fail(start, 1, 1)
        await refused(db)
        wire.dead.clear()
    await scene.age_log(LONG_AGO)
    if purged:
        assert await _purge(db) == 0
        assert told_before("status:down") in await _states(db)
    if ends:
        await scene.report(scene.agents[0], start + timedelta(minutes=2), True)
        assert wire.told() == ["down", "up"]
    else:
        await scene.fail(start, 2, 4)
        assert wire.told() == ["down", "down"]


async def test_a_parents_outage_ends_none_of_the_checks_own(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    await scene.fail(_start(), 0, 0)
    db.add(
        NotificationLog(
            alert_id=scene.alert.id,
            notification_provider_id=scene.provider.id,
            check_id=scene.check.id,
            status="suppressed",
            notification_hash="parent_down",
            sent_at=utc_now(),
        )
    )
    await db.flush()
    await scene.age_log(LONG_AGO)
    assert await _purge(db) == 0
    await scene.report(scene.agents[0], utc_now(), True)
    assert wire.told() == ["down", "up"]


async def test_a_log_an_earlier_release_purged_reads_safely(
    db: AsyncSession, wire: Wire
) -> None:
    """It kept of an outage longer than the retention its newest decision alone, whoever
    that reached: the provider that refused it is told, once, and each hears the end."""
    scene = await make_scene(db)
    second = await second_provider(scene)
    start = _start()
    await scene.fail(start, 0, 0)
    await db.execute(delete(NotificationLog))
    wire.dead.add(SECOND)
    await scene.fail(start, 1, 1)
    await refused(db, second.id)
    await scene.age_log(LONG_AGO)
    assert await _purge(db) == 0
    wire.dead.clear()
    await scene.fail(start, 2, 5)
    assert wire.told(FIRST) == ["down"] * 2
    assert wire.told(SECOND) == ["down"] * 2
    await scene.report(scene.agents[0], start + timedelta(minutes=6), True)
    assert (wire.told(FIRST)[-1], wire.told(SECOND)[-1]) == ("up", "up")


async def test_the_end_alone_left_of_an_outage_starts_the_next_afresh(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    start = _start()
    await _over_long_ago(scene, start)
    assert await _purge(db) == 1
    assert await _states(db) == ["status:up"]
    await scene.report(scene.agents[0], start + timedelta(minutes=2), True)
    await scene.fail(start, 3, 5)
    assert wire.told() == ["down", "up", "down"]


async def test_a_problems_end_is_told_once_whatever_is_purged(
    db: AsyncSession, wire: Wire
) -> None:
    """Two problems of one agent that lay across each other, the log kept a week: the
    end recorded for one is not lost while its start stays."""
    platform = await make_platform(db)
    alert, (provider,) = await platform_alert(db, FIRST)
    inner, outer = (
        PlatformProblem(
            kind=kind,
            subject_key=f"{platform.agent.id}:{kind}",
            subject_id=platform.agent.id,
            subject_name="nas",
            detail="900 of 1000",
            began_at=utc_now() - timedelta(days=began),
            opened_at=utc_now() - timedelta(days=began),
            ended_at=utc_now() - timedelta(days=ended),
        )
        for kind, began, ended in (
            (PlatformProblemKind.AGENT_NEAR_LIMIT, 12, 10),
            (PlatformProblemKind.AGENT_BACKLOG, 13, 9),
        )
    )
    db.add_all([inner, outer])
    await db.flush()
    for problem, state, ago in (
        (outer, "platform:problem", 13),
        (inner, "platform:problem", 12),
        (inner, "platform:over", 10),
        (outer, "platform:over", 9),
    ):
        db.add(
            NotificationLog(
                alert_id=alert.id,
                notification_provider_id=provider.id,
                agent_id=platform.agent.id,
                platform_problem_id=problem.id,
                status="sent",
                reached=True,
                notification_hash=state,
                sent_at=utc_now() - timedelta(days=ago),
                delivered_at=utc_now() - timedelta(days=ago),
            )
        )
        await db.flush()
    await platform.watch()
    await NotificationLogCRUD.delete_older_than(db, utc_now() - timedelta(days=7))
    await platform.watch(1)
    assert wire.told() == []
