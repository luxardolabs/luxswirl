"""A heartbeat: the job's call is a result, and so is the call that never came."""

from datetime import datetime, timedelta
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.core.heartbeat_token import heartbeat_digest
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import CheckType
from app.schemas.heartbeat_schema import HeartbeatCreate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.shared.own_credential import HEARTBEAT_TOKEN_PREFIX, mask_own_credentials
from fixtures.heartbeats import job_call
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

DAY = 86_400
HOUR = 3_600
# Long before any test: the server's start excuses nothing.
STARTED = datetime(2026, 1, 1, tzinfo=utc_now().tzinfo)


async def _heartbeat(db: AsyncSession, name: str = "backup") -> tuple[UUID, str]:
    check, token = await HeartbeatCoreService.create(
        db,
        HeartbeatCreate(display_name=name, period_seconds=DAY, grace_seconds=HOUR),
    )
    return check.id, token


async def _results(db: AsyncSession, check_id: UUID) -> list[CheckResult]:
    rows = await db.execute(
        select(CheckResult)
        .where(CheckResult.check_id == check_id)
        .order_by(CheckResult.timestamp)
    )
    return list(rows.scalars())


async def _miss(
    db: AsyncSession, now: datetime, started: datetime = STARTED
) -> list[UUID]:
    missed = []
    for check_id in await HeartbeatCoreService.overdue(db, now, started_at=started):
        if await HeartbeatCoreService.record_missed(db, check_id, now):
            missed.append(check_id)
    return missed


async def test_its_address_is_a_credential(db: AsyncSession) -> None:
    check_id, token = await _heartbeat(db)

    assert token.startswith(HEARTBEAT_TOKEN_PREFIX)
    assert mask_own_credentials(f"GET /api/v1/ping/{token}") == "GET /api/v1/ping/***"
    row = await HeartbeatCRUD.get(db, check_id)
    assert row is not None
    assert (row.token, row.token_hash) == (token, heartbeat_digest(token))
    check = await db.get(Check, check_id)
    assert check is not None
    assert (check.check_type, check.interval_seconds) == (CheckType.HEARTBEAT, DAY)


async def test_a_call_is_a_success_and_a_failed_run_a_failure(
    db: AsyncSession,
) -> None:
    check_id, token = await _heartbeat(db)

    assert await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    assert await HeartbeatCoreService.record_call(db, token, job_call(failed=True))

    first, second = await _results(db, check_id)
    assert (first.success, first.error) == (True, None)
    assert (second.success, second.error) == (False, "The job reported a failed run")


async def test_an_unknown_address_stores_nothing(db: AsyncSession) -> None:
    check_id, token = await _heartbeat(db)

    assert not await HeartbeatCoreService.record_call(
        db, token + "x", job_call(failed=False)
    )
    assert not await HeartbeatCoreService.record_call(db, "", job_call(failed=False))
    assert await _results(db, check_id) == []


async def test_a_call_that_never_came_is_a_failure(db: AsyncSession) -> None:
    check_id, token = await _heartbeat(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    called = utc_now()

    # In its grace it is only late.
    assert await _miss(db, called + timedelta(seconds=DAY + HOUR - 60)) == []
    late = called + timedelta(seconds=DAY + HOUR + 60)
    assert await _miss(db, late) == [check_id]

    missed = (await _results(db, check_id))[-1]
    assert (missed.success, missed.timestamp) == (False, late)
    assert missed.error == "No call for 25 h, expected every 24 h"
    # Said once a period while it lasts, not at every pass.
    assert await _miss(db, late + timedelta(minutes=1)) == []
    assert await _miss(db, late + timedelta(seconds=DAY + 1)) == [check_id]


async def test_the_first_call_is_waited_for_from_when_it_was_made(
    db: AsyncSession,
) -> None:
    check_id, _ = await _heartbeat(db)

    assert await _miss(db, utc_now() + timedelta(seconds=DAY)) == []
    assert await _miss(db, utc_now() + timedelta(seconds=DAY + HOUR + 60)) == [check_id]
    assert (await _results(db, check_id))[0].error == (
        "No call since it was made, expected every 24 h"
    )


async def test_a_server_that_was_down_does_not_blame_the_job(
    db: AsyncSession,
) -> None:
    check_id, token = await _heartbeat(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    back = utc_now() + timedelta(days=3)

    assert await _miss(db, back + timedelta(minutes=5), started=back) == []
    assert await _miss(db, back + timedelta(seconds=HOUR + 1), started=back) == [
        check_id
    ]


async def test_a_disabled_one_is_not_missed_nor_blamed_once_enabled(
    db: AsyncSession,
) -> None:
    check_id, token = await _heartbeat(db)
    await db.execute(update(Check).where(Check.id == check_id).values(enabled=False))

    assert await _miss(db, utc_now() + timedelta(days=5)) == []
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    assert await _results(db, check_id) == []

    await HeartbeatCRUD.move_deadline(db, check_id, utc_now() - timedelta(days=3))
    await CheckCoreService.bulk_set_enabled(
        db, [check_id], enabled=True, actor_is_admin=False
    )
    assert await _miss(db, utc_now() + timedelta(seconds=DAY + HOUR - 60)) == []
    assert await _miss(db, utc_now() + timedelta(seconds=DAY + HOUR + 60)) == [check_id]


async def test_a_call_that_beats_the_pass_wins(db: AsyncSession) -> None:
    check_id, token = await _heartbeat(db)
    late = utc_now() + timedelta(seconds=DAY + HOUR + 60)
    assert await HeartbeatCoreService.overdue(db, late, started_at=STARTED) == [
        check_id
    ]
    # The job calls after the pass listed it: its deadline has moved.
    await HeartbeatCRUD.move_deadline(db, check_id, late + timedelta(days=1), late)

    assert not await HeartbeatCoreService.record_missed(db, check_id, late)
    assert await _results(db, check_id) == []
    assert token
