"""The call that says the server is alive is made only while it could tell somebody of
an outage, and its address is a credential."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from app.core import pass_beats
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import UnreadableEncryptedValuesException
from app.models.enum_model import (
    NotificationStatus,
    PlatformProblemKind,
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.notification_log_model import NotificationLog
from app.models.outside_watch_model import OutsideWatch
from app.models.platform_problem_model import PlatformProblem
from app.models.scheduler_model import JobConfiguration
from app.notifications.providers import outside_call
from app.schemas.outside_watch_schema import OutsideWatchUpdate
from app.services.core.alive_call_core_service import AliveCallCoreService
from app.services.core.field_encryption_core_service import (
    FieldEncryptionCoreService,
)
from cryptography.fernet import Fernet
from fixtures.check_runs import api
from fixtures.envelope import api_body
from fixtures.factories import make_notification_provider
from fixtures.heartbeats import bearer
from fixtures.mail import listening
from fixtures.platform import minutes_ago, platform_alert
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

Maker = async_sessionmaker[AsyncSession]
OUTSIDE = "/api/v1/admin/alerting/outside-watch"


class Listener:
    """What the outside address was sent, and what it answers."""

    def __init__(self, port: int) -> None:
        self.url = f"http://127.0.0.1:{port}/ping/s3cret"
        self.calls: list[str] = []
        self.status = "200 OK"


@pytest_asyncio.fixture
async def outside() -> AsyncIterator[Listener]:
    made: list[Listener] = []

    async def handle(reader: Any, writer: Any) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        made[0].calls.append(head.splitlines()[0])
        writer.write(f"HTTP/1.1 {made[0].status}\r\nContent-Length: 0\r\n\r\n".encode())
        await writer.drain()
        writer.close()

    async with listening(handle) as port:
        made.append(Listener(port))
        yield made[0]


@pytest.fixture(autouse=True)
def _loops() -> Iterator[None]:
    """Both loops of this process ended a pass just now."""
    pass_beats.forget()
    pass_beats.beat(pass_beats.DECISIONS)
    pass_beats.beat(pass_beats.DELIVERIES)
    yield
    pass_beats.forget()


async def _works(maker: Maker, url: str) -> None:
    """A server whose passes ran, with an address to call."""
    async with maker() as db:
        for key in ("evaluate_silence_alerts", "watch_platform"):
            db.add(
                JobConfiguration(
                    job_key=key,
                    function_name=key,
                    display_name=key,
                    category=SchedulerJobCategory.MONITORING,
                    trigger_type=SchedulerTriggerType.INTERVAL,
                    interval_seconds=60,
                    enabled=True,
                    retry_limit=0,
                    # Still lately for the calls a test asks for minutes from now.
                    last_run_at=utc_now() + timedelta(minutes=6),
                    last_status=SchedulerExecutionStatus.SUCCESS,
                    next_run_at=utc_now(),
                )
            )
        await AliveCallCoreService.configure(db, OutsideWatchUpdate(url=url))
        await db.commit()


async def _watch(maker: Maker) -> OutsideWatch:
    async with maker() as db:
        return (await db.scalars(select(OutsideWatch))).one()


async def test_it_is_called_when_due_and_no_oftener(
    worker_db: Maker, outside: Listener
) -> None:
    await _works(worker_db, outside.url)
    now = utc_now()
    made = [
        await AliveCallCoreService.call_when_due(now + timedelta(minutes=passed))
        for passed in (0, 1, 4, 5, 6)
    ]
    assert made == [True, False, False, True, False]
    assert outside.calls == ["POST /ping/s3cret HTTP/1.1"] * 2
    watch = await _watch(worker_db)
    assert (watch.last_answered_at is not None, watch.last_error) == (True, None)


async def test_an_address_that_refuses_is_said_without_its_path(
    worker_db: Maker, outside: Listener
) -> None:
    outside.status = "404 Not Found"
    await _works(worker_db, outside.url)
    assert await AliveCallCoreService.call_when_due()
    watch = await _watch(worker_db)
    assert (watch.last_error, watch.last_answered_at) == ("HTTP 404", None)


async def _silence_job(db: AsyncSession, **values: Any) -> None:
    await db.execute(
        update(JobConfiguration)
        .where(JobConfiguration.job_key == "evaluate_silence_alerts")
        .values(**values)
    )


async def _dead_provider(db: AsyncSession, works: bool = False) -> None:
    alert, providers = await platform_alert(db, "a.example.test", "b.example.test")
    for provider in providers[1:] if works else providers:
        db.add(
            NotificationLog(
                alert_id=alert.id,
                notification_provider_id=provider.id,
                status=NotificationStatus.FAILED,
                attempts=5,
                sent_at=minutes_ago(9),
                delivered_at=minutes_ago(9),
            )
        )


async def _stuck(db: AsyncSession) -> None:
    db.add(
        PlatformProblem(
            kind=PlatformProblemKind.ALERTING_STUCK,
            subject_key="undecided",
            subject_name="Alert decisions",
            detail="x",
            began_at=minutes_ago(20),
            opened_at=minutes_ago(10),
        )
    )


@pytest.mark.parametrize(
    ("broken", "said"),
    [
        (lambda db: _silence_job(db, last_run_at=minutes_ago(11)), "did not run"),
        (
            lambda db: _silence_job(db, last_status=SchedulerExecutionStatus.FAILED),
            "did not run",
        ),
        (lambda db: _silence_job(db, enabled=False), "did not run"),
        (_dead_provider, "no notification provider works"),
        (_stuck, "alert decisions is stuck"),
    ],
)
async def test_no_call_is_made_while_nobody_would_be_told(
    worker_db: Maker, outside: Listener, broken: Any, said: str
) -> None:
    await _works(worker_db, outside.url)
    async with worker_db() as db:
        await broken(db)
        await db.commit()
    assert not await AliveCallCoreService.call_when_due()
    assert outside.calls == []
    assert said in ((await _watch(worker_db)).held_back or "")


async def test_a_provider_no_alert_uses_tells_nobody(
    worker_db: Maker, outside: Listener
) -> None:
    """A webhook left over from a trial is on and never failed, and every alert goes
    through the mail that does."""
    await _works(worker_db, outside.url)
    async with worker_db() as db:
        await _dead_provider(db)
        db.add(make_notification_provider(friendly_name="left over"))
        await db.commit()
    assert not await AliveCallCoreService.call_when_due()


async def test_an_address_that_never_ends_its_answer_is_given_up(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each byte comes within the client's own timeout, for ever."""
    monkeypatch.setattr(outside_call, "WHOLE_CALL_SECONDS", 0.5, raising=False)

    async def drip(reader: Any, writer: Any) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nX: ")
        for _ in range(60):
            writer.write(b"x")
            await writer.drain()
            await asyncio.sleep(0.05)

    async with listening(drip) as port:
        await _works(worker_db, f"http://127.0.0.1:{port}/x")
        async with asyncio.timeout(2):
            assert await AliveCallCoreService.call_when_due()
    assert (await _watch(worker_db)).last_error == "TimeoutError"


async def test_one_provider_that_works_is_enough(
    worker_db: Maker, outside: Listener
) -> None:
    await _works(worker_db, outside.url)
    async with worker_db() as db:
        await _dead_provider(db, works=True)
        await db.commit()
    assert await AliveCallCoreService.call_when_due()


@pytest.mark.parametrize("state", ["never started", "stopped passing"])
async def test_a_loop_that_ends_no_pass_stops_the_calls_and_they_come_back(
    worker_db: Maker, outside: Listener, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    await _works(worker_db, outside.url)
    if state == "never started":
        pass_beats.forget()
    else:
        began = pass_beats.monotonic()
        monkeypatch.setattr(pass_beats, "monotonic", lambda: began + 301)
    assert not await AliveCallCoreService.call_when_due()
    held = (await _watch(worker_db)).held_back or ""
    assert "alerts are not being decided; notifications are not being sent" in held

    pass_beats.beat(pass_beats.DECISIONS)
    pass_beats.beat(pass_beats.DELIVERIES)
    assert await AliveCallCoreService.call_when_due()
    assert (await _watch(worker_db)).held_back is None


async def test_two_servers_make_one_call(worker_db: Maker, outside: Listener) -> None:
    await _works(worker_db, outside.url)
    now = utc_now()
    made = await asyncio.gather(
        *(AliveCallCoreService.call_when_due(now) for _ in range(4))
    )
    assert (made.count(True), len(outside.calls)) == (1, 1)


async def test_the_address_is_an_admins_and_never_shown(
    worker_db: Maker, outside: Listener
) -> None:
    async with worker_db() as db:
        admin = await bearer(db, "admin")
        editor = await bearer(db, "editor")
        short = await bearer(db, "admin", "alerts:read", "alerts:write")
        await db.commit()
    async with api() as client:
        body = {"url": outside.url}
        refused = [
            (await client.put(OUTSIDE, json=body, headers=who)).status_code
            for who in (editor, short)
        ]
        nothing = await client.put(OUTSIDE, json={"interval_minutes": 5}, headers=admin)
        bad = [
            (await client.put(OUTSIDE, json={"url": url}, headers=admin)).status_code
            for url in ("ftp://a.example", "http://169.254.169.254/x", "nonsense")
        ]
        made = await client.put(OUTSIDE, json=body, headers=admin)
        slower = await client.put(OUTSIDE, json={"interval_minutes": 60}, headers=admin)
        called = await client.post(f"{OUTSIDE}/call", headers=admin)
        read = await client.get("/api/v1/admin/alerting", headers=admin)
        forgotten = await client.delete(OUTSIDE, headers=admin)
        none_left = await client.delete(OUTSIDE, headers=admin)

    assert refused == [403, 403]
    assert nothing.status_code == 422
    assert bad == [422, 422, 422]
    assert api_body(made)["address"] == outside.url.removesuffix("/ping/s3cret")
    assert api_body(slower)["interval_minutes"] == 60
    assert api_body(called)["success"] is True
    for answer in (made, slower, called, read):
        assert "s3cret" not in answer.text
    assert [forgotten.status_code, none_left.status_code] == [204, 404]


async def test_the_address_is_encrypted_at_rest(
    worker_db: Maker, outside: Listener
) -> None:
    await _works(worker_db, outside.url)
    async with worker_db() as db:
        stored = await db.scalar(text("SELECT url FROM outside_watches"))
    assert "s3cret" not in str(stored)
    assert (await _watch(worker_db)).url == outside.url


async def test_another_key_is_refused_for_the_address_and_the_repair_takes_it(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setattr(settings.security, "field_encryption_key", old)
    db.add(OutsideWatch(url="https://hc.example.test/s3cret", interval_minutes=5))
    await db.flush()
    monkeypatch.setattr(settings.security, "field_encryption_key", new)
    db.expunge_all()

    with pytest.raises(UnreadableEncryptedValuesException) as refused:
        await FieldEncryptionCoreService.require_readable(db)
    assert "outside_watches.url" in refused.value.message

    await FieldEncryptionCoreService.reencrypt_from(db, [old])
    await FieldEncryptionCoreService.require_readable(db)
    watch = (await db.scalars(select(OutsideWatch))).one()
    assert watch.url == "https://hc.example.test/s3cret"
