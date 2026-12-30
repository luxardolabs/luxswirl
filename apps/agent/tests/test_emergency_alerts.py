"""The agent's own alert: a listed check that fails while the server cannot be reached is
told to the webhook the agent's environment names, once in a while, and its end once."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from app import main as agent_main
from app.agent import emergency_alert
from app.agent.emergency_alert import (
    CHECKS_VARIABLE,
    SECRET_VARIABLE,
    SIGNATURE_HEADER,
    URL_VARIABLE,
    EmergencyAlerts,
    EmergencySettings,
    take_settings,
)
from app.agent.reporter import Reporter
from app.checks._json_assertions import value_failure
from app.shared.log_redaction import hide_in_logs, scrub_text

pytestmark = pytest.mark.unit

SECRET = "a-shared-secret-of-the-webhook"
PATH = "/hooks/T0001/B0002/zq7-credential-in-the-path"
VARIABLES = (URL_VARIABLE, SECRET_VARIABLE, CHECKS_VARIABLE)


class Webhook:
    """A real endpoint: what it was sent, and what it answers."""

    def __init__(self) -> None:
        self.got: list[dict[str, Any]] = []
        self.signed: list[tuple[str, bytes]] = []
        self.answers: list[int] = []
        self.silent = False
        self.slow = 0.0
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{PATH}"

    def told(self) -> list[tuple[str, str]]:
        return [
            (each["check_name"], "up" if each["is_recovery"] else "down")
            for each in self.got
        ]

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        lines = [line.split(": ", 1) for line in head.split("\r\n")[1:] if ": " in line]
        headers = {name.lower(): value for name, value in lines}
        body = await reader.readexactly(int(headers["content-length"]))
        assert head.startswith(f"POST {PATH} ")
        self.got.append(json.loads(body))
        self.signed.append((headers.get(SIGNATURE_HEADER.lower(), ""), body))
        if self.silent:
            await asyncio.sleep(30)
        await asyncio.sleep(self.slow)
        status = self.answers.pop(0) if self.answers else 204
        writer.write(f"HTTP/1.1 {status} X\r\nContent-Length: 0\r\n\r\n".encode())
        await writer.drain()
        writer.close()


@pytest_asyncio.fixture
async def webhook() -> AsyncIterator[Webhook]:
    hook = Webhook()
    server = await asyncio.start_server(hook.serve, "127.0.0.1", 0)
    hook.port = server.sockets[0].getsockname()[1]
    yield hook
    server.close()


type Answer = int | tuple[int, str] | Exception


class Server:
    """What answers a report: each status in turn, the last one again and again; one
    with a body answers with it, and an exception is raised as a client's is."""

    def __init__(self, *answers: Answer) -> None:
        self.answers = list(answers)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (answer, "")
        return httpx.Response(status, text=body)


DOWN = httpx.ConnectError("refused")
# LuxSwirl's own answer while it is busy, as its error handler builds it.
BUSY = json.dumps(
    {
        "error": "AGENT_BUSY",
        "message": "This agent is being changed by another request, so nothing was "
        "taken. Send it again.",
        "errors": [],
        "request_id": "0197f6a0",
    }
)
# nginx's own page, and a gateway's that answers in JSON.
PAGE = "<html><head><title>502 Bad Gateway</title></head></html>"
GATEWAY = json.dumps({"error": "no healthy upstream", "status": 503})
Make = Callable[..., Any]


@pytest_asyncio.fixture
async def make(tmp_path: Path, webhook: Webhook) -> AsyncIterator[Make]:
    """A reporter whose agent watches "Shop" and "Mail"."""
    made: list[Reporter] = []

    async def _make(server: Server, secret: str | None = None) -> Reporter:
        config = {
            "agent_id": "a1",
            "agent_name": "site-two",
            "server_url": "https://server.example",
            "auth_key": "k1",
            "report_storage_path": str(tmp_path),
            "report_max_retries": 2,
            "report_retry_delay": 0,
        }
        reporter = Reporter(config)
        reporter.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
        reporter.running = True
        reporter.emergency = EmergencyAlerts(
            EmergencySettings(webhook.url, secret, frozenset({"Shop", "Mail"})), config
        )
        await reporter._init_storage()
        made.append(reporter)
        return reporter

    yield _make
    for reporter in made:
        if reporter.emergency is not None:
            await reporter.emergency.aclose()
        await reporter.close()


def result(name: str, ok: bool, **over: Any) -> dict[str, Any]:
    return {
        "check_id": name,
        "display_name": name,
        "check_type": "http",
        "target": "https://user:hunter2@shop.example/cart?key=abc",
        "timestamp": time.time(),
        "success": ok,
        "latency_ms": 5.0 if ok else None,
        **({} if ok else {"error": "timed out"}),
        **over,
    }


async def send(reporter: Reporter, *results: dict[str, Any]) -> None:
    """One live batch, and what it had posted."""
    await reporter.send_batch(list(results))
    assert reporter.emergency is not None
    if reporter.emergency._telling is not None:
        await asyncio.wait_for(reporter.emergency._telling, 10)


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Move the alerts' clock on."""
    ahead = [0.0]
    real = time.monotonic
    monkeypatch.setattr(
        emergency_alert.time, "monotonic", lambda: real() + ahead[0], raising=True
    )

    def _later(seconds: float) -> None:
        ahead[0] += seconds

    return _later


async def test_a_listed_failure_is_told_once_across_two_batches(
    make: Make, webhook: Webhook
) -> None:
    reporter = await make(Server(DOWN))
    await send(reporter, result("Shop", False), result("Other", False))
    await send(reporter, result("Shop", False))
    assert webhook.told() == [("Shop", "down")]
    [message] = webhook.got
    assert message["agent_name"] == "site-two"
    assert message["error_message"] == "timed out"
    assert message["server_unreachable_since"]
    assert message["target"] == "shop.example"
    assert "hunter2" not in json.dumps(message)
    assert webhook.signed[0][0] == ""


@pytest.mark.parametrize(
    "answers",
    [
        (401,),
        (429,),
        (500,),
        (200,),
        (400,),
        # LuxSwirl's own word that it is busy, whatever came before or after it.
        ((502, BUSY),),
        ((503, BUSY),),
        ((504, BUSY),),
        ((503, BUSY), DOWN),
        ((503, BUSY), (502, PAGE)),
        ((502, PAGE), (503, BUSY)),
        (DOWN, (503, BUSY)),
        # The proxy found it again.
        ((502, PAGE), 401),
        # Connected, and never answered.
        (httpx.ReadTimeout("slow"),),
        (httpx.RemoteProtocolError("closed"),),
        ((502, PAGE), httpx.ReadTimeout("slow")),
    ],
)
async def test_a_server_that_was_reached_leaves_it_to_the_server(
    make: Make, webhook: Webhook, answers: tuple[Answer, ...]
) -> None:
    reporter = await make(Server(*answers))
    await send(reporter, result("Shop", False))
    assert webhook.got == []


@pytest.mark.parametrize(
    "answers",
    [
        ((502, PAGE),),
        ((503, PAGE),),
        ((504, PAGE),),
        (502,),
        ((503, GATEWAY),),
        # The proxy itself was away for a moment, or went after it had answered.
        (DOWN, (502, PAGE)),
        ((502, PAGE), DOWN),
        (httpx.ReadTimeout("slow"), (504, PAGE)),
    ],
)
async def test_a_proxy_that_finds_no_server_says_it_is_down(
    make: Make, webhook: Webhook, answers: tuple[Answer, ...]
) -> None:
    server = Server(*answers)
    reporter = await make(server)
    await send(reporter, result("Shop", False), result("Mail", True))
    assert webhook.told() == [("Shop", "down")]
    assert webhook.got[0]["server_unreachable_since"]
    server.answers = [200]
    await send(reporter, result("Shop", True))
    assert webhook.told() == [("Shop", "down"), ("Shop", "up")]
    assert webhook.got[1]["server_unreachable_since"] is None


async def test_a_restart_behind_a_proxy_that_a_retry_outlasts_tells_nothing(
    make: Make, webhook: Webhook
) -> None:
    reporter = await make(Server((502, PAGE), 200))
    await send(reporter, result("Shop", False))
    assert webhook.got == []


@pytest.mark.parametrize("error", [DOWN, httpx.ConnectTimeout("no route")])
async def test_a_connection_lost_and_not_made_again_is_unreachable(
    make: Make, webhook: Webhook, error: Exception
) -> None:
    """The kept connection dies first, then no new one is made."""
    reporter = await make(Server(httpx.ReadError("reset"), error))
    await send(reporter, result("Shop", False))
    assert webhook.told() == [("Shop", "down")]


@pytest.mark.parametrize("back", [False, True])
async def test_its_end_is_told_once_whether_or_not_the_server_is_back(
    make: Make, webhook: Webhook, back: bool
) -> None:
    server = Server(DOWN)
    reporter = await make(server)
    await send(reporter, result("Shop", False))
    if back:
        server.answers = [200]
    await send(reporter, result("Shop", True), result("Mail", True))
    await send(reporter, result("Shop", True))
    assert webhook.told() == [("Shop", "down"), ("Shop", "up")]
    assert (webhook.got[1]["server_unreachable_since"] is None) is back


async def test_a_failure_over_within_the_batch_is_not_told(
    make: Make, webhook: Webhook
) -> None:
    reporter = await make(Server(DOWN))
    await send(reporter, result("Shop", False), result("Shop", True))
    assert webhook.got == []


async def test_one_that_goes_on_is_told_again_after_fifteen_minutes(
    make: Make, webhook: Webhook, later: Callable[[float], None]
) -> None:
    reporter = await make(Server(DOWN))
    await send(reporter, result("Shop", False))
    later(14 * 60)
    await send(reporter, result("Shop", False))
    assert len(webhook.got) == 1
    later(61)
    await send(reporter, result("Shop", False))
    assert webhook.told() == [("Shop", "down")] * 2


async def test_one_that_comes_and_goes_is_told_once_in_fifteen_minutes(
    make: Make, webhook: Webhook
) -> None:
    reporter = await make(Server(DOWN))
    for ok in (False, True, False, True, False):
        await send(reporter, result("Shop", ok))
    assert webhook.told() == [("Shop", "down"), ("Shop", "up")]


async def test_a_message_the_webhook_refused_is_tried_again_a_minute_later(
    make: Make, webhook: Webhook, later: Callable[[float], None]
) -> None:
    webhook.answers = [500]
    reporter = await make(Server(DOWN))
    await send(reporter, result("Shop", False))
    await send(reporter, result("Shop", False))
    assert len(webhook.got) == 1
    later(61)
    await send(reporter, result("Shop", False))
    await send(reporter, result("Shop", True))
    assert webhook.told() == [("Shop", "down")] * 2 + [("Shop", "up")]


async def test_a_failure_that_comes_as_one_is_refused_waits_that_minute_too(
    make: Make, webhook: Webhook, later: Callable[[float], None]
) -> None:
    webhook.answers = [500]
    webhook.slow = 0.3
    reporter = await make(Server(DOWN))
    await reporter.send_batch([result("Shop", False)])
    await asyncio.sleep(0.1)
    await send(reporter, result("Shop", False))
    assert len(webhook.got) == 1
    later(61)
    await send(reporter, result("Shop", False))
    assert webhook.told() == [("Shop", "down")] * 2


async def test_two_checks_of_one_name_are_told_of_apart(
    make: Make, webhook: Webhook
) -> None:
    """A name is one check's among its own agent's alone, and an agent also runs the
    checks others own and replicate to it."""
    reporter = await make(Server(DOWN))
    await send(reporter, result("Shop", False, check_id="own"))
    await send(reporter, result("Shop", True, check_id="another"))
    assert webhook.told() == [("Shop", "down")]
    await send(reporter, result("Shop", False, check_id="another"))
    await send(reporter, result("Shop", True, check_id="own"))
    assert [(each["check_id"], each["is_recovery"]) for each in webhook.got] == [
        ("own", False),
        ("another", False),
        ("own", True),
    ]


async def test_one_renamed_since_still_has_its_end_told(
    make: Make, webhook: Webhook
) -> None:
    server = Server(DOWN)
    reporter = await make(server)
    await send(reporter, result("Shop", False))
    server.answers = [200]
    await send(reporter, result("Store", False, check_id="Shop"))
    await send(reporter, result("Store", True, check_id="Shop"))
    await send(reporter, result("Store", True, check_id="Shop"))
    assert webhook.told() == [("Shop", "down"), ("Shop", "up")]


TOKEN = "S3cr3tValue-9f8a7b6c"


@pytest.mark.parametrize(
    "error",
    [
        f"mysql://root:{TOKEN}@db.example/x refused",
        f"GET https://shop.example/login?token={TOKEN} failed",
        f"redirected to https://shop.example/cb?x=1&ref={TOKEN}",
        f"https://{TOKEN}@shop.example/ refused",
        f"net::ERR_FAILED at https://chat.example/a/b/{TOKEN}",
        f"Authorization: Bearer {TOKEN}",
        f"asked for odd {TOKEN}@db.lan",
        f"could not read odd host=db.lan password={TOKEN}",
        f"the stored secret {TOKEN[::-1]} came back",
    ],
)
@pytest.mark.parametrize("check_type", ["http", "synthetic"])
async def test_no_credential_of_the_error_goes_out(
    make: Make, webhook: Webhook, error: str, check_type: str
) -> None:
    hide_in_logs([TOKEN[::-1]])
    reporter = await make(Server(DOWN))
    target = error.partition("odd ")[2] or "https://shop.example"
    await send(
        reporter,
        result("Shop", False, check_type=check_type, error=error, target=target),
    )
    sent = json.dumps(webhook.got)
    assert webhook.told() == [("Shop", "down")]
    assert TOKEN not in sent
    assert TOKEN[::-1] not in sent


@pytest.mark.parametrize(
    ("reported", "shown"),
    [
        ("TimeoutError", "Synthetic check failed: TimeoutError"),
        ("AcmeLoginRefused", "Synthetic check failed"),
        (None, "Synthetic check failed"),
    ],
)
async def test_a_scripts_error_is_told_as_the_type_of_what_failed(
    make: Make, webhook: Webhook, reported: str | None, shown: str
) -> None:
    """What a script reports quotes the pages it opened, and nobody knows that the
    webhook's readers may read it."""
    reporter = await make(Server(DOWN))
    failed = result(
        "Shop",
        False,
        check_type="synthetic",
        error="Script execution failed: no order 4711 for jo@example.com",
        metrics={"synthetic": {"error_type": reported}},
    )
    await send(reporter, failed)
    assert webhook.got[0]["error_message"] == shown
    assert "4711" not in webhook.got[0]["text"]


@pytest.mark.parametrize(
    ("kind", "shown"),
    [
        ("content_mismatch", "Response did not match what the check expects"),
        ("http_status", "Unexpected HTTP status"),
        ("connection_refused", "Connection refused"),
    ],
)
async def test_a_failure_is_told_by_its_kind_never_by_what_the_target_answered(
    make: Make, webhook: Webhook, kind: str, shown: str
) -> None:
    said = value_failure(
        1, {"query": "session.id", "op": "eq", "value": "none"}, "9f27c1-the-session"
    )
    assert "9f27c1" in said
    reporter = await make(Server(DOWN))
    await send(reporter, result("Shop", False, error=said, error_kind=kind))
    [message] = webhook.got
    assert message["error_message"] == shown
    assert "Shop is DOWN since 20" in message["text"]
    assert shown in message["text"]
    assert "9f27c1" not in json.dumps(message)


async def test_a_failure_of_no_known_kind_quotes_nothing_of_the_target(
    make: Make, webhook: Webhook
) -> None:
    """The whole target goes first: masked, one no pattern reads would leave its end."""
    target = 'https://prom.example/q?query=up{job="x"}&k=quoted-in-part'
    reporter = await make(Server(DOWN))
    failed = result("Shop", False, error=f"bad target {target}", target=target)
    await send(reporter, failed | {"error_kind": "of_a_later_release"})
    [message] = webhook.got
    assert message["error_message"].startswith("bad target https://prom.example")
    assert "quoted-in-part" not in json.dumps(message)


async def test_it_says_since_when_the_check_fails(
    make: Make, webhook: Webhook, later: Callable[[float], None]
) -> None:
    """From the first failure in a row, reported to the server or not."""
    server = Server(200)
    reporter = await make(server)
    first = time.time() - 600
    await send(reporter, result("Shop", False, timestamp=first - 60))
    await send(reporter, result("Shop", True, timestamp=first - 30))
    await send(reporter, result("Shop", False, timestamp=first))
    server.answers = [DOWN]
    await send(reporter, result("Shop", False))
    [message] = webhook.got
    since = datetime.fromtimestamp(first, UTC)
    assert message["failing_since"] == since.isoformat()
    assert f"since {since:%Y-%m-%d %H:%M} UTC" in message["text"]
    await send(reporter, result("Shop", True))
    assert webhook.got[1]["failing_since"] is None


async def test_one_sent_whole_and_never_answered_is_not_sent_twice(
    make: Make,
    webhook: Webhook,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(emergency_alert, "POST_SECONDS", 0.5)
    webhook.silent = True
    reporter = await make(Server(DOWN))
    await send(reporter, result("Shop", False))
    later(120)
    await send(reporter, result("Shop", False))
    assert webhook.told() == [("Shop", "down")]


async def test_a_replayed_batch_tells_nothing(make: Make, webhook: Webhook) -> None:
    server = Server((503, BUSY))
    reporter = await make(server)
    await send(reporter, result("Shop", False))
    server.answers = [DOWN, (502, PAGE)]
    await reporter._replay_pending(
        await reporter._in_storage(reporter._process_stored_reports_sync)
    )
    await asyncio.sleep(0.1)
    assert webhook.got == []


async def test_the_signature_covers_the_time_and_the_body(
    make: Make, webhook: Webhook
) -> None:
    reporter = await make(Server(DOWN), SECRET)
    await send(reporter, result("Shop", False))
    [(header, body)] = webhook.signed
    at, _, signed = header.removeprefix("t=").partition(",v1=")
    expected = hmac.new(SECRET.encode(), f"{at}.".encode() + body, hashlib.sha256)
    assert signed == expected.hexdigest()
    assert abs(int(at) - time.time()) < 60


async def test_a_metadata_address_is_never_dialled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    alerts = EmergencyAlerts(
        EmergencySettings("https://169.254.169.254/x", None, frozenset({"Shop"})), {}
    )
    alerts.note([result("Shop", False)], unreachable=True)
    assert alerts._telling is not None
    await alerts._telling
    await alerts.aclose()
    assert "SsrfBlockedError" in str([record.__dict__ for record in caplog.records])


async def test_no_log_line_or_result_holds_the_address_or_the_secret(
    make: Make,
    webhook: Webhook,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in zip(VARIABLES, (webhook.url, SECRET, "Shop"), strict=True):
        monkeypatch.setenv(name, value)
    settings = take_settings()
    assert settings is not None
    assert SECRET not in repr(settings)
    assert PATH not in repr(settings)
    caplog.set_level(logging.DEBUG)
    webhook.answers = [500]
    reporter = await make(Server(DOWN), SECRET)
    results = [result("Shop", False), result("Mail", False)]
    await send(reporter, *results)
    assert len(webhook.got) == 2
    lines = [
        scrub_text(f"{record.getMessage()} {record.__dict__}")
        for record in caplog.records
    ]
    assert lines
    for hidden in (SECRET, PATH, webhook.url):
        assert not [line for line in lines if hidden in line]
        assert hidden not in json.dumps([results, reporter.config])


def test_what_the_agent_starts_is_not_given_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(URL_VARIABLE, f"https://hooks.example{PATH}")
    monkeypatch.setenv(SECRET_VARIABLE, SECRET)
    monkeypatch.setenv(CHECKS_VARIABLE, " Shop, ,Mail ")
    settings = take_settings()
    assert settings is not None
    assert settings.checks == {"Shop", "Mail"}
    assert not [name for name in VARIABLES if name in os.environ]
    held = subprocess.run(
        [sys.executable, "-c", "import os; print(dict(os.environ))"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert SECRET not in held
    assert PATH not in held
    assert take_settings() is None


def test_a_json_list_names_a_check_with_a_comma(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(URL_VARIABLE, "https://hooks.example/x")
    monkeypatch.setenv(CHECKS_VARIABLE, '["Shop, front", "Mail"]')
    settings = take_settings()
    assert settings is not None
    assert settings.checks == {"Shop, front", "Mail"}


@pytest.mark.parametrize(
    ("url", "checks", "named"),
    [
        ("", "Shop", URL_VARIABLE),
        ("https://hooks.example/zq7-credential", "", CHECKS_VARIABLE),
        ("https://hooks.example/zq7-credential", " , ", CHECKS_VARIABLE),
        ("https://hooks.example/zq7-credential", '["Shop"', CHECKS_VARIABLE),
        ("https://hooks.example/zq7-credential", "[1]", CHECKS_VARIABLE),
        ("http://hooks.example/zq7-credential", "Shop", URL_VARIABLE),
        ("ftp://hooks.example/zq7-credential", "Shop", URL_VARIABLE),
        ("hooks.example/zq7-credential", "Shop", URL_VARIABLE),
        ("https://", "Shop", URL_VARIABLE),
        ("https://hooks.example:port/zq7-credential", "Shop", URL_VARIABLE),
    ],
)
async def test_settings_that_cannot_work_stop_the_start_by_name(
    url: str,
    checks: str,
    named: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(URL_VARIABLE, url)
    monkeypatch.setenv(CHECKS_VARIABLE, checks)
    monkeypatch.setenv("LUXSWIRL_AUTH_KEY", "k")
    monkeypatch.setattr(sys, "argv", ["luxswirl-agent", "--validate-only"])
    assert await agent_main.main() == 1
    assert named in caplog.text
    assert "zq7-credential" not in caplog.text


def test_a_listed_check_the_agent_does_not_run_is_said_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    alerts = EmergencyAlerts(
        EmergencySettings("https://hooks.example/x", None, frozenset({"Shop", "Mial"})),
        {},
    )
    for _ in range(2):
        alerts.runs(["Shop", "Mail"])
    said = [r for r in caplog.records if getattr(r, "check_names", None) == ["Mial"]]
    assert len(said) == 1


@pytest.mark.parametrize("trickle", [False, True])
async def test_a_hostile_webhook_is_bounded_and_holds_up_no_stop(
    make: Make, trickle: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(emergency_alert, "POST_SECONDS", 2.0)

    async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            await r.readuntil(b"\r\n\r\n")
            w.write(b"HTTP/1.1 200 X\r\n" if trickle else b"")
            while True:
                w.write(b"X-A: b\r\n" if trickle else b"")
                await w.drain()
                await asyncio.sleep(0.05)
        except ConnectionError:
            pass

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reporter = await make(Server(DOWN))
    reporter.emergency = EmergencyAlerts(
        EmergencySettings(f"http://127.0.0.1:{port}/x", None, frozenset({"Shop"})), {}
    )
    clock = asyncio.get_running_loop().time
    began = clock()
    await reporter.send_batch([result("Shop", False)])
    assert clock() - began < 2, "the batch waited for the webhook"
    await asyncio.sleep(0.5)
    telling = reporter.emergency._telling
    assert telling is not None and not telling.done()
    if trickle:
        await asyncio.wait_for(telling, 6)
    began = clock()
    await reporter.stop()
    assert clock() - began < 4
    server.close()
