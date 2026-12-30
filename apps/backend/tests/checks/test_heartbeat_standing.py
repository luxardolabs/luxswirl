"""When a heartbeat is due and how it stands: enabled again, changed in an outage, called
long ago, raced, and told by its alerts."""

from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core import rate_limit
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.heartbeat_model import Heartbeat
from app.schemas.check_schema import CheckUpdate
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.heartbeat_core_service import (
    HeartbeatCoreService,
)
from fixtures.alert_scene import Wire, open_wire
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
)
from fixtures.heartbeats import (
    ADMIN,
    DAY,
    HOUR,
    bearer,
    count_results,
    job_call,
    make_heartbeat,
    minute_pass,
    set_calls,
    stored_result,
    watch_all,
)
from fixtures.outbox import decide_in, deliver_in
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

VERSIONS = Path(__file__).resolve().parents[2] / "alembic/versions"
# The one that made the table, then each that added to it, in their order.
MIGRATIONS = (
    "034_heartbeats.py",
    "052_heartbeat_schedule.py",
    "053_heartbeat_calls_and_runs.py",
    "055_heartbeat_groups.py",
)

FORM = {
    "display_name": "nightly",
    "period": "1",
    "period_unit": "days",
    "grace": "1",
    "grace_unit": "hours",
    "tags": "",
    "description": "",
    "enabled": "true",
}


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    limiter.reset()
    yield
    rate_limit.reset_ping_limits()
    limiter.reset()


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c


async def test_enabled_on_the_web_form_it_is_waited_for_a_whole_period(
    db: AsyncSession,
) -> None:
    """Disabled for a week, then enabled with the only form a heartbeat has."""
    check_id, _ = await make_heartbeat(db, enabled=False)
    await set_calls(db, check_id, due=timedelta(hours=20), called=-timedelta(days=7))
    async with web_client_as(db, "editor") as web:
        saved = await web.post(f"/heartbeats/{check_id}", data=FORM)
    assert saved.status_code == 200, saved.text

    assert await minute_pass(db, utc_now() + timedelta(hours=1, minutes=2)) == []


@pytest.mark.parametrize("path", ["patch", "bulk"])
async def test_enabled_just_before_a_deadline_it_is_waited_for_afresh(
    db: AsyncSession, client: AsyncClient, path: str
) -> None:
    """Disabled across its job's run; enabled a minute before the old deadline."""
    check_id, _ = await make_heartbeat(db)
    who = await bearer(db, "editor")
    await CheckCoreService.bulk_set_enabled(
        db, [check_id], enabled=False, actor_is_admin=False
    )
    await set_calls(db, check_id, due=timedelta(minutes=1), called=-timedelta(hours=25))
    assert await minute_pass(db) == []
    if path == "patch":
        resp = await client.patch(
            f"{ADMIN}/heartbeats/{check_id}", json={"enabled": True}, headers=who
        )
        assert resp.status_code == 200, resp.text
    else:
        await CheckCoreService.bulk_set_enabled(
            db, [check_id], enabled=True, actor_is_admin=False
        )

    assert await minute_pass(db, utc_now() + timedelta(minutes=2)) == []


async def test_control_enabled_after_the_job_excused_it(db: AsyncSession) -> None:
    check_id, _ = await make_heartbeat(db)
    await CheckCoreService.bulk_set_enabled(
        db, [check_id], enabled=False, actor_is_admin=False
    )
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    assert await minute_pass(db) == []
    await CheckCoreService.bulk_set_enabled(
        db, [check_id], enabled=True, actor_is_admin=False
    )
    assert await minute_pass(db, utc_now() + timedelta(hours=2)) == []


async def test_a_new_description_adds_no_missed_period(db: AsyncSession) -> None:
    check_id, _ = await make_heartbeat(db)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    assert await minute_pass(db) == [check_id]
    # The control: nothing more within the period.
    assert await minute_pass(db, utc_now() + timedelta(hours=2)) == []

    async with web_client_as(db, "editor") as web:
        saved = await web.post(
            f"/heartbeats/{check_id}", data=FORM | {"description": "see the runbook"}
        )
    assert saved.status_code == 200, saved.text
    assert await minute_pass(db, utc_now() + timedelta(hours=2)) == []


@pytest.mark.parametrize(
    ("period", "grace", "ago"), [(HOUR, HOUR, 90 * 60), (600, HOUR, 40 * 60)]
)
async def test_it_is_up_until_its_deadline(
    db: AsyncSession, client: AsyncClient, period: int, grace: int, ago: int
) -> None:
    """The first case is the control: a grace no longer than twice the period."""
    check_id, _ = await make_heartbeat(db, period_seconds=period, grace_seconds=grace)
    await stored_result(db, check_id, timedelta(seconds=ago))
    called = timedelta(seconds=-ago)
    await set_calls(
        db, check_id, due=called + timedelta(seconds=period + grace), called=called
    )
    assert await minute_pass(db) == []

    beat = api_body(
        await client.get(
            f"{ADMIN}/heartbeats/{check_id}", headers=await bearer(db, "viewer")
        )
    )
    assert beat["latest_status"] == "up"


async def test_a_monthly_one_is_up_past_the_results_retention(
    db: AsyncSession, client: AsyncClient
) -> None:
    """Called ten days ago, with `database.retention_days` at its least, 7: the
    result is gone, the last call is not."""
    check_id, _ = await make_heartbeat(db, period_seconds=31 * DAY)
    await stored_result(db, check_id, timedelta(days=10))
    await db.execute(delete(CheckResult).where(CheckResult.check_id == check_id))
    await set_calls(db, check_id, due=timedelta(days=21), called=-timedelta(days=10))
    beat = api_body(
        await client.get(
            f"{ADMIN}/heartbeats/{check_id}", headers=await bearer(db, "viewer")
        )
    )
    assert (beat["last_call_at"] is not None, beat["latest_status"]) == (True, "up")


async def test_two_first_heartbeats_at_once_make_one_row(worker_db: Any) -> None:
    async def make(name: str) -> UUID:
        async with worker_db() as s:
            check_id, _ = await make_heartbeat(s, display_name=name)
            await s.commit()
            return check_id

    made = await asyncio.gather(
        *(make(f"n{n}") for n in range(8)), return_exceptions=True
    )
    assert all(isinstance(m, UUID) for m in made), made
    async with worker_db() as s:
        rows = await s.scalar(
            select(func.count()).select_from(Agent).where(Agent.is_server)
        )
    assert rows == 1


async def test_two_minute_jobs_store_one_miss(worker_db: Any) -> None:
    async with worker_db() as s:
        check_id, _ = await make_heartbeat(s)
        await set_calls(
            s, check_id, due=-timedelta(minutes=1), called=-timedelta(days=2)
        )
        await s.commit()

    async def one() -> None:
        now = utc_now()
        async with worker_db() as s:
            await HeartbeatCoreService.record_missed(s, check_id, now)
            await s.commit()

    await asyncio.gather(*(one() for _ in range(4)))
    async with worker_db() as s:
        assert await count_results(s, check_id) == 1


async def test_calls_edits_misses_and_a_delete_never_deadlock(worker_db: Any) -> None:
    async def run(work: Any) -> None:
        async with worker_db() as s:
            await work(s)
            await s.commit()

    def works(check_id: UUID, token: str) -> list[Any]:
        core = HeartbeatCoreService
        off = HeartbeatUpdate(enabled=False, grace_seconds=600)
        return [
            lambda s: core.record_call(s, token, job_call(failed=True)),
            lambda s: core.update(s, check_id, off),
            lambda s: core.record_missed(s, check_id, utc_now()),
            lambda s: CheckCoreService.bulk_set_enabled(
                s, [check_id], enabled=True, actor_is_admin=False
            ),
            lambda s: core.replace_token(s, check_id),
            lambda s: CheckCoreService.delete_check(s, check_id),
        ]

    # Today's results chunk exists before the race, as on a live server: the day's first
    # result makes it, which locks the checks table whatever the race.
    async with worker_db() as s:
        _, token = await make_heartbeat(s, display_name="n-first")
        assert await HeartbeatCoreService.record_call(s, token, job_call(failed=False))
        await s.execute(delete(Check))
        await s.commit()

    errors: list[BaseException] = []
    for _ in range(8):
        async with worker_db() as s:
            check_id, token = await make_heartbeat(
                s, display_name=f"n-{uuid4().hex[:6]}"
            )
            await set_calls(
                s, check_id, due=-timedelta(minutes=1), called=-timedelta(days=2)
            )
            await s.commit()
        done = await asyncio.gather(
            *(run(work) for work in works(check_id, token)), return_exceptions=True
        )
        errors += [
            e
            for e in done
            if isinstance(e, BaseException) and "NotFound" not in type(e).__name__
        ]
    assert not errors, errors
    async with worker_db() as s:
        assert await s.scalar(select(func.count()).select_from(Heartbeat)) == 0


async def test_a_bulk_change_of_type_leaves_it(db: AsyncSession) -> None:
    check_id, _ = await make_heartbeat(db)
    done = await CheckCoreService.bulk_modify(
        db,
        [check_id],
        CheckUpdate(check_type="ping", target="192.0.2.1", timeout_seconds=5),
        actor_is_admin=True,
    )
    assert done["failure_count"] == 1
    check = await db.get(Check, check_id, populate_existing=True)
    assert check is not None
    assert (check.check_type, check.interval_seconds) == ("heartbeat", DAY)


async def test_down_and_up_again_with_a_heartbeat_told_down(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    _, token = await make_heartbeat(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await decide_in(db)
    await deliver_in(db)
    agent = make_agent()
    db.add(agent)
    await db.flush()
    kept = agent.id
    revisions = []
    for name in MIGRATIONS:
        spec = importlib.util.spec_from_file_location(name[:3], VERSIONS / name)
        assert spec is not None and spec.loader is not None
        revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(revision)
        revisions.append(revision)

    def both(session: Any) -> None:
        with Operations.context(MigrationContext.configure(session.connection())):
            for revision in reversed(revisions):
                revision.downgrade()
            for revision in revisions:
                revision.upgrade()

    await db.run_sync(both)
    left = await db.execute(text("SELECT id FROM agents"))
    assert list(left.scalars()) == [kept]
    db.expunge_all()
    await make_heartbeat(db, display_name="again")


async def test_disabled_in_an_outage_its_recovery_is_told_once(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(db)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    assert await minute_pass(db) == [check_id]
    await deliver_in(db)
    for enabled in (False, True):
        await CheckCoreService.bulk_set_enabled(
            db, [check_id], enabled=enabled, actor_is_admin=False
        )
        db.expire_all()
        await deliver_in(db)
    for _ in range(2):
        await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
        await deliver_in(db)
    assert wire.told() == ["down", "up"]


async def test_a_miss_is_told_at_once_by_an_alert_that_waits_for_three(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(
        db, trigger_config={"on_status": ["error"], "consecutive_failures": 3}
    )
    check_id, _ = await make_heartbeat(db)
    start = utc_now() - timedelta(days=4)
    await HeartbeatCRUD.move_deadline(db, check_id, start, start - timedelta(hours=25))
    told = []
    for day in range(4):
        assert await minute_pass(db, start + timedelta(days=day, minutes=1 + day))
        await deliver_in(db)
        told.append(len(wire.told()))
    assert told == [1, 1, 1, 1]


async def test_a_failed_run_then_a_missed_call_is_one_outage(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await deliver_in(db)
    await HeartbeatCoreService.replace_token(db, check_id)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    assert await minute_pass(db) == [check_id]
    await deliver_in(db)
    assert wire.told() == ["down"]


async def test_a_new_period_in_an_outage_adds_no_missed_one(db: AsyncSession) -> None:
    check_id, _ = await make_heartbeat(db)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    assert await minute_pass(db) == [check_id]

    await HeartbeatCoreService.update(db, check_id, HeartbeatUpdate(grace_seconds=600))
    assert await minute_pass(db, utc_now() + timedelta(hours=23)) == []
    # The control: a period later it is missed again.
    assert await minute_pass(db, utc_now() + timedelta(hours=25)) == [check_id]
