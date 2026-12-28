"""The call that says the server is alive is made only while it could tell somebody of
an outage, and its address is a credential."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from app.core import pass_beats
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import UnreadableEncryptedValuesException
from app.models.alert_notification_mapping_model import AlertNotificationMapping
from app.models.enum_model import (
    NotificationStatus,
    PlatformProblemKind,
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.mcp_tool_call_model import MCPToolCall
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
from app.shared import ssrf
from cryptography.fernet import Fernet
from fixtures.check_runs import api
from fixtures.envelope import api_body
from fixtures.factories import (
    make_alert,
    make_alert_notification_mapping,
    make_notification_provider,
)
from fixtures.heartbeats import bearer
from fixtures.mail import listening
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.platform import minutes_ago
from fixtures.web_client import web_client_as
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
        self.head = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
        self.waits = 0.0


@pytest_asyncio.fixture
async def outside() -> AsyncIterator[Listener]:
    made: list[Listener] = []

    async def handle(reader: Any, writer: Any) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        made[0].calls.append(head.splitlines()[0])
        await asyncio.sleep(made[0].waits)
        writer.write(made[0].head.encode())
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


async def _works(maker: Maker, url: str, *, told: bool = True) -> None:
    """A server whose passes ran, with an address to call, and unless `told` is False
    an alert that would tell of an outage."""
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
        if told:
            await _pair(db, fails=False, alert={}, provider={})
        await AliveCallCoreService.configure(db, OutsideWatchUpdate(url=url))
        await db.commit()


async def _pair(
    db: AsyncSession, *, fails: bool, alert: dict[str, Any], provider: dict[str, Any]
) -> None:
    """An alert sent through a provider, whose last send failed when `fails`."""
    a = make_alert(**{"is_global": True, **alert})
    p = make_notification_provider(**provider)
    db.add_all([a, p])
    await db.flush()
    db.add(
        make_alert_notification_mapping(alert_id=a.id, notification_provider_id=p.id)
    )
    if fails:
        db.add(
            NotificationLog(
                alert_id=a.id,
                notification_provider_id=p.id,
                status=NotificationStatus.FAILED,
                attempts=5,
                error_message="HTTP 401 Unauthorized",
                sent_at=minutes_ago(60),
                delivered_at=minutes_ago(60),
            )
        )
    await db.flush()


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
    outside.head = outside.head.replace("200 OK", "404 Not Found")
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
        await _pair(db, fails=True, alert={}, provider={})
        await db.commit()
    assert await AliveCallCoreService.call_when_due()


@pytest.mark.parametrize(
    "case",
    [
        "control: its sends fail",
        "the only provider is off",
        "the only provider's test just failed",
        "the outage alert is off",
        "only another kind of alert has a provider that works",
        "a deleted alert has a provider that works",
        "the alert's own tie to its provider is off",
        "there is no alert",
    ],
)
async def test_no_call_while_no_outage_would_reach_anybody(
    worker_db: Maker, outside: Listener, case: str
) -> None:
    await _works(worker_db, outside.url, told=False)
    async with worker_db() as db:
        if case.startswith("control"):
            await _pair(db, fails=True, alert={}, provider={})
        elif case == "the only provider is off":
            await _pair(db, fails=False, alert={}, provider={"is_enabled": False})
        elif case == "the only provider's test just failed":
            await _pair(
                db,
                fails=False,
                alert={},
                provider={
                    "last_test_at": minutes_ago(1),
                    "last_test_error": "HTTP 401 Unauthorized",
                },
            )
        elif case == "the outage alert is off":
            await _pair(db, fails=False, alert={"is_enabled": False}, provider={})
        elif case == "only another kind of alert has a provider that works":
            await _pair(db, fails=True, alert={}, provider={})
            await _pair(
                db,
                fails=False,
                alert={
                    "trigger_type": "ssl_cert_expiry",
                    "trigger_config": {"days_thresholds": [7]},
                },
                provider={},
            )
        elif case == "a deleted alert has a provider that works":
            await _pair(db, fails=True, alert={}, provider={})
            await _pair(db, fails=False, alert={"deleted_at": utc_now()}, provider={})
        elif case == "the alert's own tie to its provider is off":
            await _pair(db, fails=False, alert={}, provider={})
            await db.execute(update(AlertNotificationMapping).values(is_enabled=False))
        await db.commit()
    assert not await AliveCallCoreService.call_when_due()
    assert "no alert that is on tells of an outage" in (
        (await _watch(worker_db)).held_back or ""
    )


@pytest.mark.parametrize("changed", [False, True], ids=["control", "changed"])
async def test_a_new_address_is_not_said_to_have_answered(
    worker_db: Maker, outside: Listener, changed: bool
) -> None:
    await _works(worker_db, outside.url)
    outside.waits = 1.0
    call = asyncio.create_task(AliveCallCoreService.call_when_due())
    while not outside.calls:
        await asyncio.sleep(0.02)
    if changed:
        async with worker_db() as db:
            await AliveCallCoreService.configure(
                db, OutsideWatchUpdate(url="http://127.0.0.1:9/new")
            )
            await db.commit()
    await call
    answered = (await _watch(worker_db)).last_answered_at
    assert (answered is None) == changed


@pytest.mark.parametrize(
    "to", ["http://169.254.169.254/latest", "/elsewhere"], ids=["metadata", "itself"]
)
async def test_a_redirect_is_not_followed(
    worker_db: Maker, outside: Listener, to: str
) -> None:
    await _works(worker_db, outside.url)
    outside.head = f"HTTP/1.1 307 Moved\r\nLocation: {to}\r\nContent-Length: 0\r\n\r\n"
    await AliveCallCoreService.call_when_due()
    assert len(outside.calls) == 1
    assert (await _watch(worker_db)).last_error == "HTTP 307"


@pytest.mark.parametrize("answers", ["169.254.169.254", "::ffff:169.254.169.254"])
async def test_a_name_that_comes_to_mean_metadata_is_refused_at_the_call(
    worker_db: Maker, outside: Listener, monkeypatch: pytest.MonkeyPatch, answers: str
) -> None:
    now_at = ["93.184.216.34"]
    monkeypatch.setattr(ssrf, "resolve_host", lambda _host: list(now_at))
    await _works(worker_db, "http://rebinds.example.test/s3cret")
    now_at[0] = answers
    await AliveCallCoreService.call_when_due()
    error = (await _watch(worker_db)).last_error or ""
    assert "blocked" in error
    assert "s3cret" not in error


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


ODD = [
    "hc-ping.com/s3cret-check",
    "https:/hc-ping.com/s3cret-check",
    "https//hc-ping.com/s3cret-check",
    "htps://hc-ping.com/s3cret-check",
    " https://hc-ping.com:99999/s3cret-check",
    "https://[hc-ping.com/s3cret-check",
    "https://hc-ping.com\\@x/s3cret-check",
    "https://s3cret-user:s3cret-pass@/x",
    "s3cret-check",
    "https://no-such-host.invalid/s3cret-check",
    "https://169.254.169.254/s3cret-check",
    "https://a.example/s3cret-check\x00",
    "https://a.example/s3cret-check" + "x" * 2100,
    "curl https://hc-ping.com/s3cret-check",
]


@pytest.mark.parametrize("url", ODD)
async def test_an_address_typed_wrong_is_shown_nowhere(
    worker_db: Maker, caplog: pytest.LogCaptureFixture, url: str
) -> None:
    caplog.set_level(logging.DEBUG)
    async with worker_db() as db:
        admin = await bearer(db, "admin")
        _, token = await user_with_token(db, "admin", ["*"])
        await db.commit()
    async with api() as client:
        by_api = await client.put(OUTSIDE, json={"url": url}, headers=admin)
    async with mcp_http() as http:
        _, by_mcp = await McpCaller(http, token).call("set_outside_watch", url=url)
    async with worker_db() as db:
        async with web_client_as(db, "admin") as web:
            await db.commit()
            by_web = await web.post(
                "/alerting/outside-watch", data={"url": url, "interval_minutes": "5"}
            )
        rows = (await db.scalars(select(MCPToolCall))).all()
        audit = str([row.arguments for row in rows]) + str(
            [getattr(row, "error_message", "") for row in rows]
        )
    logged = "\n".join(
        r.getMessage() + str(r.__dict__)
        for r in caplog.records
        if not r.name.startswith(("sqlalchemy", "asyncio", "aiosqlite"))
    )
    where = {
        "api": by_api.text,
        "mcp": by_mcp,
        "web": by_web.text + str(by_web.headers),
        "audit": audit,
        "log": logged,
    }
    assert by_web.status_code < 500
    assert by_api.status_code < 500
    assert [k for k, v in where.items() if "s3cret" in v] == []


async def test_two_admins_give_the_first_address_at_once(worker_db: Maker) -> None:
    async def give(n: int) -> None:
        async with worker_db() as db:
            await AliveCallCoreService.configure(
                db, OutsideWatchUpdate(url=f"http://127.0.0.1:9/{n}")
            )
            await asyncio.sleep(0.2)
            await db.commit()

    done = await asyncio.gather(give(1), give(2), return_exceptions=True)
    assert [each for each in done if each is not None] == []
