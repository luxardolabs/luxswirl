"""A check's one-name-per-agent rule is a partial unique index, which PostgreSQL
does not count as a key: a rename or a move of a check stays FOR NO KEY UPDATE,
so it never holds up, or deadlocks with, the FOR KEY SHARE that every row naming
the check takes (a report's result, an alert decision, a dependent's parent).

A unique constraint on the two columns would make them key columns: a bulk move
of a live agent's checks would hold every moved check FOR UPDATE until the job
commits, so the agent's reports would wait for the whole job, and a report that
held one check first would deadlock with it.
"""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.integration


async def _seed(maker) -> tuple[UUID, UUID, UUID, UUID]:
    async with maker() as s:
        source = make_agent(agent_name="key-locks-source")
        target = make_agent(agent_name="key-locks-target")
        s.add_all([source, target])
        await s.flush()
        x = make_check(agent_id=source.id, display_name="x")
        y = make_check(agent_id=source.id, display_name="y")
        s.add_all([x, y])
        await s.flush()
        # Today's results chunk exists before the race, as on a live server: a
        # new chunk's foreign key locks `checks` itself.
        s.add(make_check_result(check_id=x.id, agent_id=source.id))
        await s.commit()
        return source.id, target.id, x.id, y.id


async def _report_blocked(maker, check_id: UUID, agent_id: UUID) -> bool:
    """Whether a report's result for the check waits on the check's row."""
    async with maker() as reporter:
        await reporter.execute(text("SET LOCAL lock_timeout = '1500ms'"))
        reporter.add(make_check_result(check_id=check_id, agent_id=agent_id))
        try:
            await reporter.flush()
        except DBAPIError:
            await reporter.rollback()
            return True
        await reporter.rollback()
        return False


async def test_an_in_place_bulk_change_leaves_reports_free(worker_db) -> None:
    source, _target, x, _y = await _seed(worker_db)
    async with worker_db() as mover:
        outcome = await CheckCoreService.bulk_modify(
            mover, [x], CheckUpdate(interval_seconds=90), actor_is_admin=False
        )
        assert outcome["success_count"] == 1
        assert not await _report_blocked(worker_db, x, source)
        await mover.rollback()


async def test_a_bulk_move_leaves_the_agents_reports_free(worker_db) -> None:
    source, target, x, _y = await _seed(worker_db)
    async with worker_db() as mover:
        outcome = await CheckCoreService.bulk_modify(
            mover, [x], CheckUpdate(), new_agent_id=target, actor_is_admin=False
        )
        assert outcome["success_count"] == 1
        assert not await _report_blocked(worker_db, x, source)
        await mover.rollback()


async def test_a_rename_leaves_the_agents_reports_free(worker_db) -> None:
    source, _target, x, _y = await _seed(worker_db)
    async with worker_db() as editor:
        renamed = await CheckCoreService.update_check(
            editor, x, CheckUpdate(display_name="x-renamed")
        )
        assert renamed.display_name == "x-renamed"
        assert not await _report_blocked(worker_db, x, source)
        await editor.rollback()


async def _job_beside_a_report(maker, source, update, new_agent_id, x, y):
    """A report has stored a result for x when the job starts on [y, x]; the
    report then stores a result for y."""
    report_error: BaseException | None = None
    async with maker() as reporter, maker() as mover:
        reporter.add(make_check_result(check_id=x, agent_id=source))
        await reporter.flush()
        job = asyncio.create_task(
            CheckCoreService.bulk_modify(
                mover, [y, x], update, new_agent_id=new_agent_id, actor_is_admin=False
            )
        )
        await asyncio.sleep(1.0)

        async def second_result() -> None:
            reporter.add(make_check_result(check_id=y, agent_id=source))
            await reporter.flush()

        report = asyncio.create_task(second_result())
        outcome = await asyncio.wait_for(job, 30)
        await mover.commit()
        try:
            await asyncio.wait_for(report, 30)
            await reporter.commit()
        except DBAPIError as e:
            report_error = e
            await reporter.rollback()
    return outcome, report_error


@pytest.mark.parametrize("moves", [False, True], ids=["in-place", "move"])
async def test_a_bulk_job_and_a_live_agents_report_both_finish(
    worker_db, moves: bool
) -> None:
    source, target, x, y = await _seed(worker_db)
    update = CheckUpdate() if moves else CheckUpdate(interval_seconds=90)
    outcome, report_error = await _job_beside_a_report(
        worker_db, source, update, target if moves else None, x, y
    )
    assert report_error is None, repr(report_error)[:300]
    assert (outcome["success_count"], outcome["failure_count"]) == (2, 0), outcome[
        "errors"
    ]
