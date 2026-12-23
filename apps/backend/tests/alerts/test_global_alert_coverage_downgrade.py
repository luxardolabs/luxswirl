"""The 030 downgrade and a second upgrade over realistic and dirty rows."""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
from alerts import test_global_alert_coverage_migration as rev
from app.models.check_model import Check
from app.schemas.alert_schema import AlertUpdate
from app.services.core.alert_core_service import AlertCoreService
from fixtures.factories import make_alert_check_mapping
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture(autouse=True)
async def _older_release(db: AsyncSession) -> None:
    await db.run_sync(lambda sync: rev._run(sync.connection(), "downgrade"))


async def _new_check(db: AsyncSession, **fields: Any) -> Check:
    from_check = await rev._check(db, rev.UP)
    for k, v in fields.items():
        setattr(from_check, k, v)
    await db.flush()
    return from_check


@pytest.mark.parametrize("muted", [False, True], ids=["control", "muted"])
async def test_a_check_made_after_the_upgrade_stays_watched_by_a_muted_alert(
    db: AsyncSession, muted: bool
) -> None:
    """The operator mutes the alert for the maintenance, downgrades, unmutes."""
    alert = await rev._status_alert(db)
    await rev._made_at(db, alert, 5)
    await rev._upgrade(db)
    check = await _new_check(db)
    if muted:
        await AlertCoreService.update_alert(db, alert.id, AlertUpdate(is_enabled=False))
    await rev._step(db, "downgrade")
    await db.execute(text("UPDATE alerts SET is_enabled = true"))
    # What the older release reads: a mapping row, or the alert does not cover it.
    assert await rev._mapped(db, alert) == {check.id: True}


async def test_dirty_rows_go_down_and_up_again(db: AsyncSession) -> None:
    alert = await rev._status_alert(db)
    deleted = await rev._status_alert(db)
    broken = await rev._global(db, "threshold", operator=None, value=None)
    empty = await rev._global(db, "status_change", consecutive_failures="3")
    nodata = await rev._global(db, "no_data", missed_intervals=0)
    for a in (alert, deleted, broken, empty, nodata):
        await rev._made_at(db, a, 5)
    await db.execute(
        text("UPDATE alerts SET deleted_at = now() WHERE id = :i"), {"i": deleted.id}
    )
    await db.execute(
        text("UPDATE alerts SET trigger_config = 'null'::json WHERE id = :i"),
        {"i": broken.id},
    )
    down = await rev._check(db, rev.DOWN)
    off = await _new_check(db, enabled=False)
    bare = await rev._check(db)  # never reported
    odd = await _new_check(
        db,
        assignment_mode="replicate",
        agent_selector={"agent_ids": None, "tags": None},
    )
    nosel = await _new_check(db, assignment_mode="distribute", agent_selector=None)
    mapped_off = await rev._check(db, rev.DOWN)
    db.add(
        make_alert_check_mapping(
            alert_id=alert.id, check_id=mapped_off.id, is_enabled=False
        )
    )
    await rev._upgrade(db)
    assert await rev._held(db, alert) == {down.id}
    assert await rev._held(db, deleted) == set()
    made = await _new_check(db, enabled=False)
    await rev._step(db, "downgrade")
    rows = await rev._mapped(db, alert)
    assert rows.pop(mapped_off.id) is False
    assert down.id not in rows
    assert set(rows) == {off.id, bare.id, odd.id, nosel.id, made.id}
    assert await rev._mapped(db, deleted) == {}
    await rev._upgrade(db)
    assert await rev._held(db, alert) == {down.id}
    await rev._step(db, "downgrade")
    await rev._upgrade(db)
    assert await rev._held(db, alert) == {down.id}


@pytest.mark.parametrize("ended", [False, True], ids=["still held", "hold ended"])
async def test_an_outage_told_before_the_downgrade_is_not_lost_after_another_upgrade(
    db: AsyncSession, ended: bool
) -> None:
    alert = await rev._status_alert(db)
    check = await rev._check(db, rev.DOWN)
    await rev._made_at(db, alert, 5)
    await rev._upgrade(db)
    if ended:
        await rev._report(db, check, **rev.UP)
        await rev._report(db, check, **rev.DOWN)
        assert await rev._states(db, alert, check) == ["status:down"]
    await rev._step(db, "downgrade")
    await rev._upgrade(db)
    await rev._report(db, check, **rev.UP)
    await rev._report(db, check, **rev.DOWN)
    downs = [s for s in await rev._states(db, alert, check) if s == "status:down"]
    assert len(downs) == 1 + ended


# ── Several agents under a hold ─────────────────────────────────────────────


async def test_a_held_replicate_check_whose_failing_agent_leaves(
    db: AsyncSession,
) -> None:
    """The failing agent is paused: the outage is over; the other's is told of."""
    alert = await rev._status_alert(db)
    check = await rev._replicated(db, failing=[rev.DOWN], passing=[rev.UP])
    failing = await rev._agent_that(db, check, **rev.DOWN)
    passing = await rev._agent_that(db, check, **rev.UP)
    await rev._upgrade(db)
    assert await rev._held(db, alert) == {check.id}
    await db.execute(
        text("UPDATE agents SET approval_status = 'paused' WHERE id = :i"),
        {"i": failing},
    )
    db.expire_all()
    await rev._report_from(db, check, passing, **rev.UP)
    await rev._report_from(db, check, passing, **rev.DOWN)
    assert await rev._states(db, alert, check) == ["status:down"]


@pytest.mark.parametrize("trigger", ["status_change", "threshold"])
async def test_a_held_replicate_check_both_failing_then_one_recovers(
    db: AsyncSession, trigger: str
) -> None:
    """The check never came up: nothing is told until it does, then the next is."""
    bad = {"success": False, "latency_ms": 900.0}
    good = {"success": True, "latency_ms": 5.0}
    alert = await rev._global(db, trigger, operator=">", value=100)
    check = await rev._replicated(db, one=[bad, bad], two=[bad])
    ids = [
        r[0]
        for r in await db.execute(
            text("SELECT DISTINCT agent_id FROM check_results WHERE check_id = :c"),
            {"c": check.id},
        )
    ]
    await rev._upgrade(db)
    one, two = ids
    await rev._report_from(db, check, one, **good)
    await rev._report_from(db, check, two, **bad)
    assert await rev._states(db, alert, check) == []
    await rev._report_from(db, check, two, **good)
    assert await rev._held(db, alert) == set()
    await rev._report_from(db, check, two, **bad)
    assert len(await rev._states(db, alert, check)) == 1


async def test_a_held_distribute_check_handed_to_another_agent(
    db: AsyncSession,
) -> None:
    """The outage at the upgrade goes on at the agent that takes the check over."""
    alert = await rev._status_alert(db)
    check = await rev._replicated(db, one=[rev.DOWN], two=[rev.DOWN])
    await db.execute(
        update(Check).where(Check.id == check.id).values(assignment_mode="distribute")
    )
    ids = [
        r[0]
        for r in await db.execute(
            text("SELECT DISTINCT agent_id FROM check_results WHERE check_id = :c"),
            {"c": check.id},
        )
    ]
    await rev._upgrade(db)
    assert await rev._held(db, alert) == {check.id}
    stored = await db.get(Check, check.id)
    assert stored is not None
    for agent_id in (ids[0], ids[1], ids[0]):
        await rev._report_from(db, stored, agent_id, **rev.DOWN)
    # A good result, then a new outage: told of, whoever runs it.
    await rev._report_from(db, stored, ids[0], **rev.UP)
    await rev._report_from(db, stored, ids[1], **rev.UP)
    await rev._report_from(db, stored, ids[1], **rev.DOWN)
    downs = [s for s in await rev._states(db, alert, check) if s == "status:down"]
    assert len(downs) == 1
