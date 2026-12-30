"""What a job sends as it says that it failed: its end is kept, as text an editor reads,
and goes out with the alert as the job's own words."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from uuid import UUID

import pytest
from app.api import deps
from app.api.v1.routers import ping_router
from app.core import rate_limit
from app.core.datetime_utils import utc_now
from app.core.job_output import (
    KEPT_BYTES,
    MOST_READ_BYTES,
    LastBytes,
    output_to_send,
    without_links,
)
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.notifications.providers.base import NotificationContext
from app.notifications.providers.email import EmailNotificationProvider
from app.notifications.providers.homeassistant import HomeAssistantNotificationProvider
from app.notifications.providers.webhook import WebhookNotificationProvider
from app.services.core import heartbeat_core_service
from app.services.core.notification_core_service import check_notification
from fixtures.alert_scene import Wire, open_wire
from fixtures.envelope import api_body
from fixtures.heartbeats import ADMIN, bearer, make_heartbeat, watch_all
from fixtures.outbox import deliver_in
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LOG = "copying /srv\ntar: /srv/db: Cannot open: Permission denied\n"


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _kept(db: AsyncSession, check_id: UUID) -> list[tuple[bool, str | None]]:
    rows = await db.execute(
        select(CheckResult.success, CheckResult.response_data)
        .where(CheckResult.check_id == check_id)
        .order_by(CheckResult.timestamp)
    )
    return [(success, said) for success, said in rows]


async def _fail(client: AsyncClient, token: str, body: bytes | None = None) -> None:
    answer = await client.post(f"/api/v1/ping/{token}/fail", content=body)
    assert answer.status_code == 200, answer.text


async def test_only_a_failures_end_is_kept(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db)
    async with web_client_as(db, "editor") as client:
        await client.post(f"/api/v1/ping/{token}", content=b"all well")
        await _fail(client, token)
        await _fail(client, token, LOG.encode())
        lines = b"".join(b"line %06d\n" % n for n in range(200_000))
        await _fail(client, token, lines)

    ran, silent, short, long = await _kept(db, check_id)
    assert (ran, silent) == ((True, None), (False, None))
    assert short == (False, LOG.strip())
    assert long[1] is not None
    assert len(long[1]) <= KEPT_BYTES
    # Whole lines, to the last.
    assert long[1].startswith("line ") and long[1].endswith("line 199999")


async def _text(*chunks: bytes) -> str | None:
    async def body() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    said = LastBytes()
    await said.read(body())
    return said.text()


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        (b"", None),
        (b" \n\n", None),
        (b"a\x00b\xff\xed\xa0\x80", "ab\ufffd\ufffd\ufffd\ufffd"),
        (b"\x1b[31mred\x1b[0m\r\nnext\x07", "red\nnext"),
        (b"\x1b]0;title\x07kept \x1b]unended", "kept unended"),
        ("caf\u00e9 \u202egnp\u061c.exe".encode(), "caf\u00e9 gnp.exe"),
        (b"\x1b[1mfailed\x1b(B\x1b[m", "failed"),
        ("a\u2028b\x0bc".encode(), "a\nb\nc"),
        (
            b"psql postgresql://u:hunter2@db/x\npassword=abc123",
            "psql postgresql://***@db/x\npassword=***",
        ),
    ],
)
async def test_what_is_kept_is_text(sent: bytes, kept: str | None) -> None:
    assert await _text(sent) == kept


REASON = "tar: Cannot open: Permission denied"
# No key is written out whole here, or a scan for secrets would find one.
KIND = "RSA PRIVATE KEY"


@pytest.mark.parametrize(
    "line",
    [
        "> Authorization: Bearer eyJhbGciOi.hunter2.sig",
        '{"user": "bob", "password": "hunter2"}',
        "password: hunter2",
        "api_key: hunter2",
        "\x1b[1menv: \x1b(B\x1b[mPASS=hunter2",
        "token: hunter2",
        "X-Api-Key: hunter2",
        "> Authorization: Basic hunter2",
        "AWS_SECRET_ACCESS_KEY: hunter2",
        "spring.datasource.password: hunter2",
        "password: correct hunter2",
        '{"token": "hunter2", "user": "bob"}',
        '{"pin": 1, "api_key": "a\\"hunter2"}',
        '{"log": "{\\"password\\": \\"hunter2\\"}"}',
        "{'client_secret': 'hunter2'}",
        "+ mysql --password hunter2 -h db",
        "remote: gh" + "p_hunter2" + "a" * 30,
        "db:\n  password: |\n    hunter2\n    hunter2\n  user: bob",
        '{\n "password":\n  "hunter2"\n}',
        '{\n  "tokens": [\n    "hunter2"\n  ]\n}',
        '{\n  "secret": {\n    "value": "hunter2"\n  }\n}',
        "passwords:\n- hunter2\n- hunter2",
        "token:\n  hunter2",
        'Parameters: {"user"=>"u", "password"=>"hunter2"}',
        "[password] => hunter2",
        "STATEMENT:  ALTER ROLE bob PASSWORD 'hunter2';",
        "DB_PASSWORD=abc&hunter2",
        "+ export DB_PASS=ab#hunter2",
        "APP_SECRET=ab;hunter2",
        "+ curl -u bob" + ":hunter2 https://a.example.com",
        "got a bad token: hunter2 was refused",
        "could not use token: Bearer hunter2",
        "sk-ant-" + "hunter2" * 3,
    ],
)
async def test_a_logs_credentials_are_hidden(line: str) -> None:
    kept = await _text(f"start\n{line}\n{REASON}".encode())
    assert kept is not None and "hunter2" not in kept
    assert kept.startswith("start\n") and kept.endswith(REASON)


@pytest.mark.parametrize(
    "log",
    [
        f"https://backup.example.com refused\n{REASON}\nmailing ops@example.com",
        f"session=42 opened; copying\nkey=7\n{REASON}\nexit 2",
        f"opened session=42\n{REASON}\nexit 2; giving up",
        f"auth: {REASON}",
        f"auth.example.com:443: {REASON}",
        f"/srv/token: {REASON}",
        f"keys: 12 copied. {REASON}",
        f'{{"token_count": 5, "error": "{REASON}"}}',
        f"--no-token-check --token -v {REASON}",
        f"password: |\n  hunter2\n{REASON}",
        f"expected '-----BEGIN {KIND}-----' in /etc/k\n{REASON}",
        f"{REASON}\nno -----END {KIND}----- in /etc/k",
        f"Enter password:\n{REASON}",
    ],
)
async def test_the_reason_survives_the_masking(log: str) -> None:
    """One line's credential hides nothing of the next."""
    kept = await _text(log.encode())
    assert REASON in (kept or "") and REASON in (output_to_send(kept) or "")


@pytest.mark.parametrize(
    ("log", "why"),
    [
        ('failed to get token: Post "https://a/t": deadline exceeded', "deadline"),
        ("02:00:00 read secret: open /run/x: permission denied", "permission denied"),
        ("Error saving credentials: exit status 1, disk full", "disk full"),
        ("x.service: Failed to load credentials: No such file", "such file"),
        ("./backup.sh: line 3: token: unbound variable", "variable"),
        ("cat: token: No such file or directory", "file or directory"),
        ("TokenExpiredError: jwt expired", "jwt expired"),
        ("botocore.NoCredentialsError: Unable to locate any", "Unable to locate"),
        ("java.security.InvalidKeyException: Illegal key size", "Illegal key"),
        ("wrong passphrase: cannot decrypt archive", "decrypt archive"),
    ],
)
async def test_a_reason_after_a_secrets_name_survives(log: str, why: str) -> None:
    """`what failed: why` is how most programs say it."""
    assert why in (await _text(log.encode()) or "")


KEY = (
    f"-----BEGIN {KIND}-----\n{'Ab1+' * 16}\n{'Cd2/' * 16}\nEf3=\n-----END {KIND}-----"
)


@pytest.mark.parametrize(
    ("log", "kept"),
    [
        (f"key is\n{KEY}\n{REASON}", f"key is\n***\n{REASON}"),
        # Its start was cut off, or its end never came.
        (f"{KEY[40:]}\n{REASON}", f"***\n***\n***\n***\n{REASON}"),
        (f"{REASON}\n{KEY[32:]}\nend", f"{REASON}\n***\n***\n***\n***\nend"),
        (f"{REASON}\n{KEY[:120]}", f"{REASON}\n***\n***\n***"),
        # PGP's, whose last lines are short.
        (
            f"{'Ab1+' * 16}\nCd2=\n=x9Zq\n-----END PGP {KIND[4:]} BLOCK-----",
            "***\n***\n***\n***",
        ),
    ],
)
async def test_a_private_key_is_not_kept(log: str, kept: str) -> None:
    assert await _text(log.encode()) == kept


async def test_a_forms_field_is_read_as_what_was_put_in_it() -> None:
    sent = (
        b"log=start+now%0Apassword%3Dhunter2%0Apostgresql%3A%2F%2Fu%3Ahunter2%40db%2Fx"
    )
    assert await _text(sent) == "log=start now\npassword=***\npostgresql://***@db/x"


@pytest.mark.parametrize("length", [5000, 9000, 20_000])
async def test_a_long_line_is_not_lost_to_a_short_one_after_it(length: int) -> None:
    whole = await _text(b"w" * length + b"\nexit 1")
    assert whole is not None and len(whole) == KEPT_BYTES
    kept = await _text(b"why " * (length // 4) + b"\nexit 1\n")
    assert kept is not None and kept.endswith("why \nexit 1")
    assert KEPT_BYTES - 8 <= len(kept) <= KEPT_BYTES


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("https://a.example.com/x", "https[:]//a.example.com/x"),
        ("http:/a.example.com", "http[:]/a.example.com"),
        ("at a.example.com/login now", "at a[.]example[.]com/login now"),
        ("ops@example.com", "ops[@]example.com"),
        ("mailto:ops@example.com", "mailto[:]ops[@]example.com"),
        ("WWW2.example.com", "WWW2[.]example.com"),
        ("/srv/site.com/a: line 3 of run.sh", "/srv/site.com/a: line 3 of run.sh"),
    ],
)
def test_an_address_is_no_link(said: str, shown: str) -> None:
    assert without_links(said) == shown


@pytest.mark.parametrize("before", range(0, 24, 4))
async def test_a_password_in_the_one_line_cut_is_not_kept(before: int) -> None:
    word = b"correct-horse-battery"
    line = (
        b'{"e":"' + b"p" * 9000 + b'","dsn":"postgresql://u:' + word + b'@db/x","p":"'
    )
    for window in (KEPT_BYTES, 2 * KEPT_BYTES):
        rest = window - (len(word) - before) - len(b'@db/x","p":"') - 2
        kept = await _text(line + b"q" * rest + b'"}')
        assert kept is not None and kept.endswith('q"}')
        assert "horse" not in kept and "battery" not in kept, kept[:60]


async def test_a_cut_password_is_not_kept() -> None:
    """The cut falls inside a URL, whose rest no longer reads as one."""
    tail = b"5432-secret@db/x failed\n" + b"x" * (KEPT_BYTES - 30) + b"\nend"
    kept = await _text(b"y" * 9000 + b" postgresql://u:hunter" + tail)
    assert kept is not None and "secret" not in kept and kept.endswith("end")


async def test_reading_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    given = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal given
        while True:
            given += 1
            yield b"z" * 65_536

    said = LastBytes()
    await asyncio.wait_for(said.read(endless()), 30)
    assert given * 65_536 == MOST_READ_BYTES
    assert said.text() == "z" * KEPT_BYTES


async def test_a_job_that_never_finishes_saying_why_still_failed(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ping_router, "READ_SECONDS", 0.2)
    check_id, token = await make_heartbeat(db)

    async def stalls() -> AsyncIterator[bytes]:
        yield b"half a "
        await asyncio.sleep(5)
        yield b"line"

    async with web_client_as(db, "viewer") as client:
        answer = await client.post(f"/api/v1/ping/{token}/fail", content=stalls())
    assert answer.status_code == 200
    assert [success for success, _ in await _kept(db, check_id)] == [False]


async def test_a_flood_of_failures_stores_few_of_their_texts(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every call counts, but the address stores the text of only so many an hour."""
    # As calls spread over the hour, past none of the limit by the minute.
    monkeypatch.setattr(deps, "count_ping", lambda _: None)
    check_id, token = await make_heartbeat(db)
    async with web_client_as(db, "viewer") as client:
        await _fail(client, token)
        for _ in range(rate_limit.PING_OUTPUTS + 1):
            await _fail(client, token, b"why")
        other_id, other = await make_heartbeat(db, display_name="other")
        await _fail(client, other, b"why")

    said = [text for _, text in await _kept(db, check_id)]
    # A call that said nothing spent nothing.
    assert said == [None, *["why"] * rate_limit.PING_OUTPUTS, None]
    assert await _kept(db, other_id) == [(False, "why")]


async def test_a_flood_costs_no_masking(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is not to be stored is not masked, on the event loop, first."""
    check_id, token = await make_heartbeat(db)
    monkeypatch.setattr(heartbeat_core_service, "may_keep_ping_output", lambda _: False)
    monkeypatch.setattr(LastBytes, "text", lambda _: pytest.fail("masked"))
    async with web_client_as(db, "viewer") as client:
        await _fail(client, token, b"why")
    assert await _kept(db, check_id) == [(False, None)]


async def test_the_panel_shows_it_as_the_jobs_own(db: AsyncSession) -> None:
    """While it is down for that, and in the list of its calls from then on. The card of a failed answer kept (an http check's) reads the same column."""
    check_id, token = await make_heartbeat(db)
    async with web_client_as(db, "editor") as client:
        await _fail(client, token, b"the disk is full")
        panel = (await client.get(f"/check/{check_id}")).text
        assert panel.count("the disk is full") == 2
        assert "The end of what the job sent" in panel
        assert "Last Failed Answer" not in panel
        await client.post(f"/api/v1/ping/{token}")
        panel = (await client.get(f"/check/{check_id}")).text
        assert panel.count("the disk is full") == 1
        assert "The end of what the job sent" not in panel


async def test_a_kept_answer_goes_out_with_no_alert(db: AsyncSession) -> None:
    """An http check's kept answer sits in the same column as a job's words."""
    result = CheckResult(
        success=False,
        error="HTTP 500",
        response_data="Access denied for jane@example.test",
        timestamp=utc_now(),
    )
    check = Check(check_type="http", display_name="api", target="https://a.example.com")
    assert check_notification(check, result).job_output is None
    check.check_type = "heartbeat"
    assert check_notification(check, result).job_output is not None


async def test_an_editor_reads_it_and_a_viewer_does_not(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db)
    hostile = "<script>alert(1)</script> https://evil.example.com/x"
    seen: dict[str, tuple[object, ...]] = {}
    for role in ("editor", "viewer"):
        async with web_client_as(db, role) as client:
            await _fail(client, token, hostile.encode())
            who = await bearer(db, role)
            beat = await client.get(f"{ADMIN}/heartbeats/{check_id}", headers=who)
            results = f"{ADMIN}/checks/{check_id}/results"
            (newest, *_) = api_body(await client.get(results, headers=who))["items"]
            one = await client.get(f"{results}/{newest['id']}", headers=who)
            panel = (await client.get(f"/check/{check_id}")).text
        assert "<script>alert(1)" not in panel
        assert 'href="https://evil' not in panel
        seen[role] = (
            api_body(beat)["last_output"],
            api_body(one)["response_data"],
            "evil.example.com" in panel,
        )
    assert seen == {
        "editor": (hostile, hostile, True),
        "viewer": (None, None, False),
    }

    # It is gone from sight once the job runs well.
    async with web_client_as(db, "editor") as client:
        await client.post(f"/api/v1/ping/{token}")
        beat = await client.get(
            f"{ADMIN}/heartbeats/{check_id}", headers=await bearer(db, "editor")
        )
    assert api_body(beat)["last_output"] is None


async def test_the_alert_carries_it(db: AsyncSession, wire: Wire) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(db)
    said = f"{LOG}see https://logs.example.com/run/s3cret-path"
    async with web_client_as(db, "viewer") as client:
        await client.post(f"/api/v1/ping/{token}")
        await _fail(client, token, said.encode())
    await deliver_in(db)
    ((_, context),) = wire.got
    assert context.job_output is not None
    assert "Permission denied" in context.job_output
    # Its path can be a token, as in every address a notification names.
    assert "s3cret-path" not in context.job_output
    assert "Permission" not in context.headline

    async with web_client_as(db, "viewer") as client:
        shown: dict[str, object] = {}
        for role in ("editor", "viewer"):
            who = await bearer(db, role)
            page = await client.get(f"{ADMIN}/notification-logs", headers=who)
            assert "s3cret-path" not in page.text
            (row,) = api_body(page)["items"]
            shown[role] = row["message"]["job_output"]
    assert shown == {"editor": context.job_output, "viewer": None}


def _context(output: str | None) -> NotificationContext:
    return NotificationContext(
        check_name="nightly",
        check_type="heartbeat",
        target="heartbeat",
        agent_id=None,
        status="error",
        error_message="The job reported a failed run",
        job_output=output,
    )


def test_each_provider_shows_it_as_the_jobs_own() -> None:
    hostile = "Status: UP\n<b>x</b> https://evil.example.com WWW.evil.example.com"
    context = _context(hostile)
    assert WebhookNotificationProvider._build_payload(context)["job_output"] == hostile
    home = HomeAssistantNotificationProvider._build_ha_payload(context)
    assert home["data"]["job_output"] == hostile
    assert "evil" not in home["msg"]

    mail = EmailNotificationProvider(
        {
            "hostname": "mail.example.com",
            "port": 25,
            "from_email": "a@example.com",
            "to_email": "b@example.com",
        }
    )
    message = mail._build_message(context)
    assert "evil" not in message["Subject"]
    text, page = (
        part.get_content()
        for part in message.walk()
        if part.get_filename() is None and not part.is_multipart()
    )
    assert "\n> Status: UP\n> <b>x</b> https[:]//evil" in text
    assert "&lt;b&gt;x&lt;/b&gt;" in page and "<b>x</b>" not in page
    for body in (text, page):
        assert "://evil" not in body and "www.evil" not in body.lower()

    plain = mail._build_message(_context(None))
    assert "what the job sent" not in plain.as_string()
