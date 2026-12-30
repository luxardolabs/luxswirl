"""The address a heartbeat's job calls: open to anyone who has it, and saying nothing
to anyone who does not."""

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.datetime_utils import utc_now
from app.core.heartbeat_token import new_heartbeat_token
from app.db.defaults.scheduler_templates import DEFAULT_JOB_CONFIGURATIONS
from app.main import app
from app.models.check_result_model import CheckResult
from app.schemas.heartbeat_schema import HeartbeatCreate
from app.services.core import heartbeat_core_service
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.services.core.scheduler_core_service import SchedulerCoreService
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


@pytest_asyncio.fixture
async def job(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    """The job's machine: no session, no token but the address itself."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        yield client


async def _heartbeat(db: AsyncSession) -> tuple[UUID, str]:
    check, token = await HeartbeatCoreService.create(
        db,
        HeartbeatCreate(
            display_name="backup", period_seconds=86_400, grace_seconds=3_600
        ),
    )
    return check.id, token


async def _outcomes(db: AsyncSession, check_id: UUID) -> list[bool]:
    rows = await db.execute(
        select(CheckResult.success)
        .where(CheckResult.check_id == check_id)
        .order_by(CheckResult.timestamp)
    )
    return list(rows.scalars())


async def test_a_call_is_taken(db: AsyncSession, job: AsyncClient) -> None:
    check_id, token = await _heartbeat(db)

    ran = await job.post(f"/api/v1/ping/{token}")
    failed = await job.post(f"/api/v1/ping/{token}/fail")

    assert (ran.status_code, failed.status_code) == (200, 200), ran.text
    assert await _outcomes(db, check_id) == [True, False]
    assert token not in ran.text
    assert ran.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_a_link_preview_says_nothing(
    db: AsyncSession, job: AsyncClient, method: str
) -> None:
    check_id, token = await _heartbeat(db)

    for path in (f"/api/v1/ping/{token}", f"/api/v1/ping/{token}/fail"):
        assert (await job.request(method, path)).status_code == 405
    assert await _outcomes(db, check_id) == []


async def test_what_a_job_sends_is_not_read(db: AsyncSession, job: AsyncClient) -> None:
    check_id, token = await _heartbeat(db)

    resp = await job.post(f"/api/v1/ping/{token}", content=b"\xff{not json")

    assert resp.status_code == 200
    assert await _outcomes(db, check_id) == [True]


async def test_every_wrong_address_reads_the_same(
    db: AsyncSession, job: AsyncClient
) -> None:
    _, token = await _heartbeat(db)

    bodies = set()
    for wrong in (new_heartbeat_token(), token[:-1], token.upper(), "x", "%00"):
        resp = await job.post(f"/api/v1/ping/{wrong}")
        assert resp.status_code == 404
        body = resp.json()
        bodies.add((body["error"], body["message"]))
        assert wrong not in resp.text
    assert len(bodies) == 1


async def test_guesses_run_out_and_the_jobs_own_calls_do_not(
    db: AsyncSession, job: AsyncClient
) -> None:
    check_id, token = await _heartbeat(db)

    codes = [
        (await job.post(f"/api/v1/ping/{new_heartbeat_token()}")).status_code
        for _ in range(rate_limit.PING_GUESSES + 1)
    ]

    assert codes[0] == 404
    assert codes[-1] == 429
    assert (await job.post(f"/api/v1/ping/{token}")).status_code == 200
    assert await _outcomes(db, check_id) == [True]


async def test_one_address_cannot_fill_the_results(
    db: AsyncSession, job: AsyncClient
) -> None:
    check_id, token = await _heartbeat(db)

    codes = [
        (await job.post(f"/api/v1/ping/{token}")).status_code
        for _ in range(rate_limit.PING_CALLS + 1)
    ]

    assert codes[-1] == 429
    assert set(codes[:-1]) == {200}
    assert len(await _outcomes(db, check_id)) == rate_limit.PING_CALLS


async def test_the_minute_job_stores_a_missed_call(
    db: AsyncSession, worker_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_id, _ = await _heartbeat(db)
    await db.commit()
    later = utc_now() + timedelta(days=2)
    monkeypatch.setattr(heartbeat_core_service, "utc_now", lambda: later)

    counts = await SchedulerCoreService().job_functions["check_heartbeats"]()

    assert counts == {"missed": 1, "overran": 0, "failed": 0}
    assert await _outcomes(db, check_id) == [False]


def test_the_minute_job_runs_on_every_install() -> None:
    config = next(
        each
        for each in DEFAULT_JOB_CONFIGURATIONS
        if each["job_key"] == "check_heartbeats"
    )
    assert (config["enabled"], config["interval_seconds"]) == (True, 60)
    # Never switched off by itself: a missed backup would go untold.
    assert config["retry_limit"] == 0
