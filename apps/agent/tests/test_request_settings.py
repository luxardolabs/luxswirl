"""Headers, a body and `connect_to` on http and json checks: what is sent, where it
goes, and what a redirect or an echo gives away."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import ipaddress
import json
import ssl
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.agent import http_client
from app.checks import _ssrf_policy
from app.checks._secrets import GivenSecrets
from app.checks.base import BaseCheck, CheckConfigError
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.shared.request_settings import ConnectTo, headers_refusal
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

VALUE = "tok/en+with=odd&chars"


class Site:
    """A server on loopback that records what it is asked and answers as told."""

    def __init__(self, answer: Callable[[str], str] | None = None) -> None:
        self.asked: list[str] = []
        self.answer = answer or (lambda _: "ok")
        self.port = 0
        self._server: asyncio.Server | None = None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                length = 0
                for line in head.lower().split("\r\n"):
                    if line.startswith("content-length:"):
                        length = int(line.partition(":")[2])
                body = (await reader.readexactly(length)).decode()
                self.asked.append(head + body)
                said = self.answer(head + body)
                if not said.startswith("HTTP/"):
                    said = (
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(said.encode())}"
                        f"\r\n\r\n{said}"
                    )
                writer.write(said.encode())
                await writer.drain()
        writer.close()

    async def open(self, tls: ssl.SSLContext | None = None) -> Site:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=tls)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def close(self) -> None:
        if self._server:
            self._server.close()
            self._server.close_clients()


def _redirect(status: int, to: str) -> str:
    return f"HTTP/1.1 {status} Moved\r\nLocation: {to}\r\nContent-Length: 0\r\n\r\n"


@pytest_asyncio.fixture
async def sites() -> AsyncIterator[Callable[..., Any]]:
    opened: list[Site] = []

    async def make(
        answer: Callable[[str], str] | None = None, tls: ssl.SSLContext | None = None
    ) -> Site:
        opened.append(await Site(answer).open(tls))
        return opened[-1]

    yield make
    await http_client.aclose_all()
    for site in opened:
        await site.close()


def _check(kind: type[BaseCheck], target: str, **config: Any) -> BaseCheck:
    return kind(
        {
            "check_id": str(uuid4()),
            "name": "c",
            "check_type": "http" if kind is HTTPCheck else "json",
            "target": target,
            "timeout": 5,
            "retries": 1,
            **config,
        }
    )


def _secret(*origins: str, value: str = VALUE, **fields: Any) -> GivenSecrets:
    return GivenSecrets([{"name": "s", "value": value, "origins": origins, **fields}])


async def test_the_headers_and_body_are_sent_as_they_are_written(
    sites: Callable[..., Any],
) -> None:
    site = await sites(lambda _: '{"ok": "yes"}')
    url = f"http://127.0.0.1:{site.port}/api"
    sent = {
        "headers": {"X-Api-Key": "abc", "Authorization": "Bearer t"},
        "body": '{"q": 1}',
        "method": "POST",
    }

    assert (await _check(HTTPCheck, url, **sent).run())["success"]
    judged = await _check(
        JSONCheck, url, json_path="ok", expected_value="yes", **sent
    ).run()
    assert judged["success"], judged

    for asked in site.asked:
        assert asked.startswith("POST /api ")
        assert "X-Api-Key: abc\r\n" in asked
        assert "Authorization: Bearer t\r\n" in asked
        assert asked.endswith('\r\n\r\n{"q": 1}')
    assert "Content-Type: application/json" in site.asked[1]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_to_another_host_carries_no_header(
    sites: Callable[..., Any], status: int
) -> None:
    other = await sites()
    first = await sites(
        lambda _: _redirect(status, f"http://localhost:{other.port}/next")
    )
    result = await _check(
        HTTPCheck,
        f"http://127.0.0.1:{first.port}/",
        headers={"X-Api-Key": "abc", "Authorization": "Bearer t", "Cookie": "a=b"},
    ).run()

    assert result["success"], result
    (asked,) = other.asked
    for kept_back in ("abc", "Bearer", "a=b"):
        assert kept_back not in asked


async def test_a_redirect_on_the_same_host_keeps_them_and_one_back_does_not(
    sites: Callable[..., Any],
) -> None:
    other = await sites(lambda _: _redirect(302, f"http://127.0.0.1:{first.port}/back"))

    def answer(asked: str) -> str:
        if asked.startswith("GET / "):
            return _redirect(302, "/second")
        if asked.startswith("GET /second"):
            return _redirect(302, f"http://localhost:{other.port}/")
        return "ok"

    first = await sites(answer)
    result = await _check(
        HTTPCheck, f"http://127.0.0.1:{first.port}/", headers={"X-Api-Key": "abc"}
    ).run()

    assert result["success"], result
    assert ["abc" in asked for asked in first.asked] == [True, True, False]


@pytest.mark.parametrize("status", [307, 308])
async def test_a_body_is_not_sent_on_to_another_host(
    sites: Callable[..., Any], status: int
) -> None:
    other = await sites()
    first = await sites(lambda _: _redirect(status, f"http://localhost:{other.port}/"))
    result = await _check(
        HTTPCheck, f"http://127.0.0.1:{first.port}/", method="POST", body="private"
    ).run()

    assert not result["success"]
    assert "redirects to another address" in result["error"]
    assert not other.asked


async def test_a_secret_is_put_in_as_it_is_sent_and_an_echo_of_it_is_masked(
    sites: Callable[..., Any],
) -> None:
    site = await sites(lambda asked: json.dumps({"you_sent": asked}))
    origin = f"http://127.0.0.1:{site.port}"
    config = {
        "headers": {"Authorization": "Bearer {{secret:s}}"},
        "body": '{"token": "{{secret:s}}"}',
        "method": "POST",
        "secrets": _secret(origin),
        "keep_failed_answer": True,
    }
    guess = [{"on": "body", "op": "contains", "value": VALUE}]
    result = await _check(HTTPCheck, origin, assertions=guess, **config).run()

    assert f"Authorization: Bearer {VALUE}\r\n" in site.asked[0]
    assert json.loads(site.asked[0].split("\r\n\r\n")[1]) == {"token": VALUE}
    # An assertion that guesses right is told no more than one that guesses wrong.
    assert not result["success"]
    assert "***" in result["response_data"]
    # The assertion's own text is the check's; nothing else says the value.
    del result["error"]
    assert VALUE not in json.dumps(result)
    assert "content-length" not in result["metrics"]["response"]["headers"]


@pytest.mark.parametrize(
    ("body", "headers", "written"),
    [
        ("{{secret:s}}", {}, VALUE),
        (
            "a=1&token={{secret:s}}",
            {"Content-Type": "application/x-www-form-urlencoded"},
            "a=1&token=tok%2Fen%2Bwith%3Dodd%26chars",
        ),
        ('{"t":"{{secret:s}}"}', {}, '{"t":"say \\"hi\\" now"}'),
    ],
)
async def test_a_value_stays_one_value_in_the_body(
    sites: Callable[..., Any], body: str, headers: dict[str, str], written: str
) -> None:
    site = await sites()
    origin = f"http://127.0.0.1:{site.port}"
    value = 'say "hi" now' if "hi" in written else VALUE
    await _check(
        HTTPCheck,
        origin,
        method="POST",
        body=body,
        headers=headers,
        secrets=_secret(origin, value=value),
    ).run()

    assert site.asked[0].split("\r\n\r\n")[1] == written


async def test_a_secret_goes_nowhere_its_address_does_not_say(
    sites: Callable[..., Any],
) -> None:
    other = await sites()
    first = await sites(lambda _: _redirect(302, f"http://localhost:{other.port}/?x=1"))
    origin = f"http://127.0.0.1:{first.port}"
    headers = {"X-Token": "{{secret:s}}"}
    away = await _check(
        HTTPCheck, origin, headers=headers, secrets=_secret(origin)
    ).run()
    assert "secret does not go there" in away["error"]
    assert not other.asked

    site = await sites()
    for origins in ([], [f"https://127.0.0.1:{site.port}"], ["http://127.0.0.1:1"]):
        check = _check(
            HTTPCheck,
            f"http://127.0.0.1:{site.port}",
            headers=headers,
            secrets=_secret(*origins),
        )
        with pytest.raises(CheckConfigError, match="may not be sent to"):
            await check.run()
    # Where it is dialled counts, not the name alone.
    dialled = _check(
        HTTPCheck,
        "http://api.example.test",
        headers=headers,
        connect_to=f"127.0.0.1:{site.port}",
        secrets=_secret("http://api.example.test"),
    )
    with pytest.raises(CheckConfigError, match="may not be sent to"):
        await dialled.run()
    assert not site.asked


def _certificate(tmp_path: Path, name: str, days: int) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(name), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / f"{name}.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return context


async def test_connect_to_dials_the_address_and_keeps_the_name(
    sites: Callable[..., Any], tmp_path: Path
) -> None:
    names: list[str | None] = []
    context = _certificate(tmp_path, "origin.example.test", days=40)
    context.sni_callback = lambda _sock, name, _ctx: names.append(name)
    site = await sites(tls=context)

    result = await _check(
        HTTPCheck,
        "https://origin.example.test/",
        connect_to=f"127.0.0.1:{site.port}",
        verify_ssl=False,
    ).run()

    assert result["success"], result
    assert "Host: origin.example.test\r\n" in site.asked[0]
    # One connection: the certificate is the one it was given.
    assert names == ["origin.example.test"]
    details = result["metrics"]["response"]["ssl_certificate"]
    assert details["subject"] == "origin.example.test"

    unverified = await _check(
        HTTPCheck,
        "https://origin.example.test/",
        connect_to=f"127.0.0.1:{site.port}",
    ).run()
    assert not unverified["success"]


async def test_a_connection_dialled_elsewhere_is_never_the_targets(
    sites: Callable[..., Any],
) -> None:
    """Pooled under the target's name, it would be the next check's connection."""
    real, decoy = await sites(), await sites()
    url = f"http://127.0.0.1:{real.port}/"
    dialled = _check(HTTPCheck, url, connect_to=f"127.0.0.1:{decoy.port}")
    assert (await dialled.run())["success"]
    assert (await _check(HTTPCheck, url, headers={"X-Api-Key": "k"}).run())["success"]

    assert len(decoy.asked) == 1
    assert "X-Api-Key: k" in real.asked[0]


@pytest.mark.parametrize("address", ["169.254.169.254:80", "[fe80::1]:80"])
async def test_connect_to_is_judged_as_a_target_is(address: str) -> None:
    result = await _check(
        HTTPCheck, "http://site.example.test/", connect_to=address
    ).run()
    assert not result["success"]
    assert "blocked" in result["error"].lower()


async def test_connect_to_follows_the_private_networks_setting(
    sites: Callable[..., Any],
) -> None:
    site = await sites()
    _ssrf_policy.apply_server_policy({"block_private_networks": True})
    try:
        result = await _check(
            HTTPCheck, "http://site.example.test/", connect_to=f"127.0.0.1:{site.port}"
        ).run()
    finally:
        _ssrf_policy.apply_server_policy({"block_private_networks": False})
    assert not result["success"]
    assert not site.asked


@pytest.mark.parametrize(
    "bad",
    [
        {"Host": "evil.example.test"},
        {"host": "evil.example.test"},
        {"Content-Length": "5"},
        {"Transfer-Encoding": "chunked"},
        {"Connection": "close"},
        {"X Y": "1"},
        {"": "1"},
        {"X-A": "1\r\nX-B: 2"},
        {"X-A": "caf\u00e9"},
        {"X-A": "1", "x-a": "2"},
    ],
)
def test_headers_no_check_sends(bad: dict[str, str]) -> None:
    assert headers_refusal(bad)
    with pytest.raises(CheckConfigError):
        _check(HTTPCheck, "http://x.test", headers=bad)


def test_a_check_with_a_secret_asks_for_no_piece_of_the_page() -> None:
    assert headers_refusal({"Range": "bytes=0-9"}) is None
    with pytest.raises(CheckConfigError, match="Range"):
        _check(
            HTTPCheck,
            "http://x.test",
            headers={"Range": "bytes=0-9", "X-T": "{{secret:s}}"},
        )


@pytest.mark.parametrize(
    "text", ["10.0.0.5", "10.0.0.5:0", "a.test:80/x", "u@a.test:80", ":80", "", "a:b"]
)
def test_what_is_no_address_to_connect_to(text: str) -> None:
    with pytest.raises(ValueError, match="connect_to is"):
        ConnectTo.parse(text)


def test_an_address_to_connect_to() -> None:
    assert ConnectTo.parse("[2001:db8::5]:8443") == ConnectTo("2001:db8::5", 8443)
    assert str(ConnectTo.parse("[2001:db8::5]:8443")) == "[2001:db8::5]:8443"
    assert ConnectTo.parse("Origin.Example.test:443").host == "origin.example.test"
