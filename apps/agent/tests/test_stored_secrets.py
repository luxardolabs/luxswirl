"""A stored secret the agent is given goes to the origins it names and nowhere else,
and comes back in no result or log line."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import struct
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.agent.features import agent_features, takes_secrets
from app.checks._secrets import GivenSecrets
from app.checks.base import BaseCheck, CheckConfigError
from app.checks.mysql import MySQLCheck
from app.checks.postgres import PostgreSQLCheck
from app.shared.agent_protocol import FEATURE_SECRETS
from app.shared.log_redaction import hide_in_logs, scrub
from app.shared.secret_mask import SecretMask
from app.shared.secret_reference import Origin
from test_mysql_tls import _handshake

VALUE = "p@ss/w:rd%41+x="


def _given(origin: str, **fields: Any) -> GivenSecrets:
    return GivenSecrets([{"name": "db", "value": VALUE, "origins": [origin], **fields}])


async def _listening(
    answer: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
) -> tuple[asyncio.Server, int, bytearray]:
    """A server that says what `answer` does, then records what it is sent."""
    received = bytearray()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with contextlib.suppress(
            TimeoutError, ConnectionError, asyncio.IncompleteReadError
        ):
            await answer(reader, writer)
            while chunk := await asyncio.wait_for(reader.read(4096), timeout=1):
                received.extend(chunk)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], received


async def _asks_for_password(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """PostgreSQL: no TLS, then the password in plain text."""
    (length,) = struct.unpack("!I", await reader.readexactly(4))
    if length == 8:  # an SSLRequest
        await reader.readexactly(4)
        writer.write(b"N")
        (length,) = struct.unpack("!I", await reader.readexactly(4))
    await reader.readexactly(length - 4)
    writer.write(b"R" + struct.pack("!II", 8, 3))
    await writer.drain()


async def _greets(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """MySQL: a greeting that offers no TLS and asks for the password as it is."""
    greeting = _handshake(0x1 | 0x8 | 0x200 | 0x8000 | 0x80000)
    writer.write(greeting.replace(b"mysql_native_password", b"mysql_clear_password\0"))
    await writer.drain()


async def _run(kind: str, url: str, secrets: object) -> dict[str, Any]:
    check_class = {"postgresql": PostgreSQLCheck, "mysql": MySQLCheck}[kind]
    check: BaseCheck = check_class(
        {
            "check_id": str(uuid4()),
            "name": "login",
            "check_type": "postgres" if kind == "postgresql" else kind,
            "target": "the database",
            "connection_string": url,
            "timeout": 3,
            "retries": 1,
            "secrets": secrets,
        }
    )
    return await check.run()


@pytest.mark.parametrize(
    ("kind", "server_says", "options"),
    [
        ("postgresql", _asks_for_password, "?sslmode=disable"),
        ("mysql", _greets, "?ssl=false"),
    ],
)
async def test_whoever_answers_without_tls_is_told_the_password_only_with_leave(
    kind: str, server_says: Any, options: str
) -> None:
    server, port, received = await _listening(server_says)
    origin = f"{kind}://127.0.0.1:{port}"
    url = f"{kind}://u:{{{{secret:db}}}}@127.0.0.1:{port}/app"
    async with server:
        result = await _run(kind, url, _given(origin))
        assert result["success"] is False
        assert VALUE.encode() not in received
        with pytest.raises(CheckConfigError, match="TLS"):
            await _run(kind, url + options, _given(origin))
        assert VALUE.encode() not in received

        # With leave, as it was typed: no character of it named another host.
        await _run(kind, url + options, _given(origin, allow_unverified_tls=True))
    assert VALUE.encode() in received


@pytest.mark.parametrize("kind", ["postgresql", "mysql"])
async def test_an_address_the_secret_does_not_name_is_not_even_reached(
    kind: str,
) -> None:
    server, port, received = await _listening(_asks_for_password)
    url = f"{kind}://u:{{{{secret:db}}}}@127.0.0.1:{port}/app"
    async with server:
        for elsewhere in (
            f"{kind}://127.0.0.1:{port + 1}",
            f"{kind}://localhost:{port}",
            f"http://127.0.0.1:{port}",
        ):
            with pytest.raises(CheckConfigError, match="may not be sent to"):
                await _run(kind, url, _given(elsewhere, allow_unverified_tls=True))
    assert not received


async def test_a_withheld_secret_says_why_and_sends_nothing() -> None:
    url = "postgresql://u:{{secret:db}}@127.0.0.1:1/app"
    with pytest.raises(CheckConfigError, match="not given to this agent"):
        await _run(
            "postgresql",
            url,
            GivenSecrets([{"name": "db", "refused": "It is not given to this agent"}]),
        )
    # An older server sends none at all.
    with pytest.raises(CheckConfigError, match="gave no value"):
        await _run("postgresql", url, None)


class _Echoes(BaseCheck):
    """A check whose target quotes what it was sent, in every form."""

    async def run(self) -> dict[str, Any]:
        said = " ".join(
            [
                VALUE,
                quote(VALUE, safe=""),
                base64.b64encode(f"user:{VALUE}".encode()).decode(),
                json.dumps(VALUE),
            ]
        )
        return self.create_result(
            success=False,
            error=f"refused: {said}",
            response_data=said,
            metrics={"response": {"headers": {"x-echo": VALUE, VALUE: "1"}}},
        )


async def test_a_result_carries_no_form_of_it() -> None:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    executor = CheckExecutor(
        config={"agent_id": "a"},
        metrics={
            "checks_executed": 0,
            "checks_succeeded": 0,
            "checks_failed": 0,
            "result_queue_max_size": 0,
        },
        check_stats={
            "echo": {"successes": 0, "failures": 0, "total_runs": 0, "total_latency": 0}
        },
        semaphore=CheckSlots(1),
        result_queue=queue,
        last_state={},
        run_id="r",
    )
    await executor.run_check(
        _Echoes(
            {
                "check_id": str(uuid4()),
                "name": "echo",
                "check_type": "http",
                "target": "https://db.example.test",
                "secrets": _given("https://db.example.test"),
            }
        )
    )

    sent = json.dumps(queue.get_nowait())

    for form in (
        VALUE,
        quote(VALUE, safe=""),
        base64.b64encode(VALUE.encode()).decode()[:12],
    ):
        assert form not in sent
    assert "***" in sent


@pytest.mark.parametrize(
    "value",
    ["a-token-of-20-letters", VALUE, "Bearer abcdefgh12", "dXNlcjpodW50ZXIyLXB3"],
)
def test_the_mask_knows_the_forms_a_target_writes(value: str) -> None:
    mask = SecretMask([value])
    for before in ("", "a", "ab", "user:"):
        encoded = base64.b64encode((before + value + "!").encode()).decode()
        assert mask.text(encoded) != encoded
        assert mask.text(encoded.replace("+", "-").replace("/", "_")) != encoded
    for text in (
        value,
        quote(value),
        re.sub("%[0-9A-F]{2}", lambda x: x[0].lower(), quote(value, safe="")),
        json.dumps(value),
    ):
        assert value not in mask.text(f"<{text}>")
        assert "***" in mask.text(f"<{text}>")
    if value.startswith("Bearer"):
        assert mask.text("no such token: abcdefgh12") == "no such token: ***"
    if value.startswith("dXN"):
        assert mask.text("wrong password hunter2-pw") == "wrong password ***"


def test_a_log_line_carries_no_form_of_it() -> None:
    hide_in_logs(["log-only-value-1"])

    line = scrub(
        {
            "message": "Illegal header value b'log-only-value-1'",
            "extra": {"url": "https://x/?t=log-only-value-1"},
        }
    )

    assert "log-only-value-1" not in json.dumps(line)


def test_a_secret_prints_without_its_value() -> None:
    assert VALUE not in repr(_given("https://a.test").get("db"))


@pytest.mark.parametrize(
    ("url", "takes"),
    [
        ("https://luxswirl.example.com", True),
        ("http://luxswirl_server:9000", True),
        ("http://127.0.0.1:9000", True),
        ("http://192.168.1.20:9000", False),
        ("http://nas.local:9000", False),
        ("", False),
    ],
)
def test_it_asks_for_secrets_only_where_nobody_reads_them_on_the_way(
    url: str, takes: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LUXSWIRL_ALLOW_SECRETS_OVER_HTTP", raising=False)
    assert takes_secrets(url) is takes
    assert (FEATURE_SECRETS in agent_features({"server_url": url})) is takes
    monkeypatch.setenv("LUXSWIRL_ALLOW_SECRETS_OVER_HTTP", "true")
    assert takes_secrets(url) is True


@pytest.mark.parametrize(
    "text",
    [
        "https://*.example.test",
        "https://a.test/path",
        "https://u@a.test",
        "https://a.test?x=1",
        "https://a.test\\@evil.test",
        "https://a.test:99999",
        "https://",
        "a.test",
        "https://a.test b.test",
    ],
)
def test_what_is_no_origin(text: str) -> None:
    with pytest.raises(ValueError, match="An origin is"):
        Origin.parse(text)


def test_origins_compare_as_a_client_connects() -> None:
    assert Origin.parse("HTTPS://API.Example.test:443/") == Origin.of(
        "https", "api.example.test.", None
    )
    assert Origin.parse("http://[::1]:80") == Origin.of("http", "0:0:0:0:0:0:0:1", 80)
    assert Origin.parse("mariadb://db") == Origin.parse("mysql://db:3306")
    assert str(Origin.parse("http://[::1]:8080")) == "http://[::1]:8080"


def test_a_host_that_reads_as_two_names_is_neither() -> None:
    """`straße.example` is `strasse.example` to one rule and another name to the next,
    and two people can own the two."""
    for scheme in ("https", "postgresql"):
        with pytest.raises(
            ValueError, match="xn--strae-oqa.example or strasse.example"
        ):
            Origin.parse(f"{scheme}://stra\u00dfe.example")
    meant = Origin.parse("https://xn--strae-oqa.example")
    assert meant != Origin.parse("https://strasse.example")
    assert Origin.parse("https://b\u00fccher.example") == Origin.parse(
        "https://xn--bcher-kva.example"
    )
