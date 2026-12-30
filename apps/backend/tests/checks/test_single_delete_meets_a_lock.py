"""The delete of one check is a request's, and takes its results with it. What holds the
results' table meanwhile (the database compressing a day of them, a report that is the
first of its day) has it answered busy, within its statement timeout, never cut off."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import pytest
from alerts.test_silence_alerts import _agent, _check
from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckBusyException
from app.crud.check_crud import CheckCRUD
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_check_result
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration
type Maker = async_sessionmaker[AsyncSession]

COMPRESSED = """
    SELECT compress_chunk(chunk) FROM show_chunks(
        'check_results', older_than => now() - interval '19 days',
        newer_than => now() - interval '22 days'
    ) chunk
"""
FIRST_OF_ITS_DAY = """
    INSERT INTO check_results (id, timestamp, agent_id, check_id, success)
    SELECT gen_random_uuid(), now() - interval '300 days', agent_id, id, true
    FROM checks WHERE id = :other
"""


async def _two_checks(maker: Maker) -> tuple[UUID, UUID]:
    """A check with a result of three weeks ago, and another."""
    async with maker() as db:
        agent = await _agent(db)
        check = await _check(db, agent, last_result_ago=None)
        other = await _check(db, agent, last_result_ago=None, display_name="other")
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                timestamp=utc_now() - timedelta(days=21),
            )
        )
        ids = check.id, other.id
        await db.commit()
    return ids


async def _delete(maker: Maker, check_id: UUID) -> None:
    async with maker() as db:
        await db.execute(text("SET LOCAL statement_timeout = '1000ms'"))
        await CheckCoreService.delete_check(db, check_id)
        await db.commit()


async def _is_there(maker: Maker, check_id: UUID) -> bool:
    async with maker() as db:
        return await CheckCRUD.exists(db, check_id)


@pytest.mark.parametrize(
    "held", [COMPRESSED, FIRST_OF_ITS_DAY], ids=["compression", "a-days-first-report"]
)
async def test_a_delete_that_meets_the_results_held_is_answered_busy(
    worker_db: Maker, held: str
) -> None:
    check, other = await _two_checks(worker_db)
    async with worker_db() as holder:
        done = await holder.execute(
            text(held), {"other": other} if ":other" in held else {}
        )
        assert held is FIRST_OF_ITS_DAY or done.all()  # control: a day was compressed
        with pytest.raises(CheckBusyException):
            await _delete(worker_db, check)
        await holder.rollback()
    assert await _is_there(worker_db, check)

    await _delete(worker_db, check)
    assert not await _is_there(worker_db, check)


async def test_a_delete_that_takes_too_long_by_itself_is_answered_busy(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    check, _ = await _two_checks(worker_db)
    async with worker_db() as db:
        await db.execute(text("SET LOCAL statement_timeout = '500ms'"))
        real = db.flush

        async def long_flush() -> None:
            await real()
            await db.execute(select(func.pg_sleep(5)))

        async def delete(row: object) -> None:
            await type(db).delete(db, row)
            monkeypatch.setattr(db, "flush", long_flush)

        monkeypatch.setattr(db, "delete", delete)
        with pytest.raises(CheckBusyException):
            await CheckCoreService.delete_check(db, check)
    assert await _is_there(worker_db, check)


async def test_a_delete_leaves_the_connection_its_own_wait_for_locks(
    worker_db: Maker,
) -> None:
    check, _ = await _two_checks(worker_db)
    async with worker_db() as db:
        await db.execute(text("SET LOCAL statement_timeout = '1000ms'"))
        before = await db.scalar(text("SHOW lock_timeout"))
        await CheckCoreService.delete_check(db, check)
        assert await db.scalar(text("SHOW lock_timeout")) == before
