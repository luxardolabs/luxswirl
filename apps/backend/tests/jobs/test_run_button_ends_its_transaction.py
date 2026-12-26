"""The Run button waits for a job with no transaction of its own open.

The database ends a transaction left idle for 30 seconds, and the request signs the
admin in within one; a job may take hours. The app's engine here ends one after a
second, and the job takes three.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from app.core.config import settings
from app.db.database import AsyncSessionLocal
from app.main import app
from app.models.enum_model import (
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.scheduler_model import JobConfiguration, JobExecution
from app.models.session_model import Session
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.scheduler_core_service import scheduler_service
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

pytestmark = pytest.mark.integration

type Maker = async_sessionmaker[AsyncSession]
KEY = "waited_for"
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def impatient(worker_db: Maker) -> AsyncIterator[AsyncEngine]:
    """The app's sessions on an engine whose idle transactions end in a second."""
    engine = create_async_engine(
        WORKER_DATABASE_URL,
        connect_args={
            "server_settings": {"idle_in_transaction_session_timeout": "1000"}
        },
    )
    bound = AsyncSessionLocal.kw["bind"]
    AsyncSessionLocal.configure(bind=engine)
    try:
        yield engine
    finally:
        AsyncSessionLocal.configure(bind=bound)
        await engine.dispose()


@pytest.fixture
def held(impatient: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The job; how many connections the app held as each of its runs went on."""
    seen: list[int] = []
    out = 0

    def taken(*_: object) -> None:
        nonlocal out
        out += 1

    def given_back(*_: object) -> None:
        nonlocal out
        out -= 1

    event.listen(impatient.sync_engine, "checkout", taken)
    event.listen(impatient.sync_engine, "checkin", given_back)

    async def job() -> dict[str, int]:
        seen.append(out)
        await asyncio.sleep(3)
        return {"deleted": 1}

    monkeypatch.setitem(scheduler_service.job_functions, KEY, job)
    return seen


async def _press_run(maker: Maker, role: str | None) -> Response:
    async with maker() as s:
        s.add(
            JobConfiguration(
                job_key=KEY,
                function_name=KEY,
                display_name="Waited For",
                category=SchedulerJobCategory.SYSTEM,
                trigger_type=SchedulerTriggerType.INTERVAL,
                interval_seconds=3600,
                enabled=True,
                next_run_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        user = make_user(role=role or "admin")
        s.add(user)
        await s.flush()
        _, token = await AuthCoreService().create_session(s, user.id)
        await s.execute(update(Session).values(last_activity_at=LONG_AGO))
        await s.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
        headers={"Origin": "https://test", "HX-Request": "true"},
    ) as client:
        if role is not None:
            client.cookies.set(settings.security.session_cookie_name, token)
        return await client.post(f"/scheduler/jobs/{KEY}/run")


async def test_a_run_longer_than_an_idle_transaction_may_last_answers_with_its_row(
    worker_db: Maker, held: list[int]
) -> None:
    answer = await _press_run(worker_db, "admin")

    assert answer.status_code == 200, answer.text[:300]
    assert f'id="job-row-{KEY}"' in answer.text
    # What the row shows an admin alone, read after the transaction ended.
    assert "Reset retries and re-enable" in answer.text
    assert "Job completed" in answer.headers["HX-Trigger"]
    assert held == [0], "the request kept a connection while the job ran"
    async with worker_db() as s:
        (run,) = await s.scalars(select(JobExecution))
        signed_in = (await s.scalars(select(Session))).one()
    assert run.status == SchedulerExecutionStatus.SUCCESS
    assert signed_in.last_activity_at is not None
    assert signed_in.last_activity_at > LONG_AGO


@pytest.mark.parametrize("role", ["viewer", "editor", None])
async def test_no_one_but_an_admin_starts_a_run(
    worker_db: Maker, held: list[int], role: str | None
) -> None:
    answer = await _press_run(worker_db, role)

    assert answer.status_code == 204
    assert "HX-Redirect" in answer.headers
    assert held == []
    async with worker_db() as s:
        assert list(await s.scalars(select(JobExecution))) == []
