"""What an http check sends, where, and what is hidden of the answer. Loopback only."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

import pytest
from app.checks import _ssrf_http
from app.checks.base import CheckConfigError
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from test_request_settings import VALUE, Site, _check, _redirect, _secret, sites

__all__ = ["sites"]


def _names_lead_to_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    async def lookup(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr(_ssrf_http, "lookup_allowed_addresses", lookup)


@pytest.mark.parametrize(
    "host", ["evil.example", "xn--strae-oqa.example", "stra\u00dfe.example"]
)
async def test_a_secret_goes_to_no_other_registrable_name(
    sites: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    """xn--strae-oqa.example and strasse.example are two names, of two owners."""
    _names_lead_to_loopback(monkeypatch)
    site = await sites()
    check = _check(
        HTTPCheck,
        f"http://{host}:{site.port}/",
        headers={"X-T": "{{secret:s}}"},
        secrets=_secret(f"http://strasse.example:{site.port}"),
    )
    with contextlib.suppress(CheckConfigError):
        await check.run()
    assert not [a for a in site.asked if VALUE in a], site.asked


@pytest.mark.parametrize("name", ["X-Session", "Cookie"])
async def test_a_header_survives_a_redirect_on_its_own_address(
    sites: Callable[..., Any], name: str
) -> None:
    site = await sites(
        lambda a: _redirect(302, "/two") if a.startswith("GET / ") else "ok"
    )
    await _check(
        HTTPCheck, f"http://127.0.0.1:{site.port}/", headers={name: "sid=abc"}
    ).run()
    assert ["sid=abc" in a for a in site.asked] == [True, True]


@pytest.mark.parametrize("user", ["", "u:p@"])
async def test_the_checks_own_authorization_is_what_is_sent(
    sites: Callable[..., Any], user: str
) -> None:
    site = await sites()
    await _check(
        HTTPCheck,
        f"http://{user}127.0.0.1:{site.port}/",
        headers={"Authorization": "Bearer mine"},
    ).run()
    assert "Authorization: Bearer mine\r\n" in site.asked[0]


@pytest.mark.parametrize("own", [{}, {"User-Agent": "probe"}])
async def test_a_hop_elsewhere_still_names_an_agent(
    sites: Callable[..., Any], own: dict[str, str]
) -> None:
    other = await sites()
    first = await sites(lambda _: _redirect(302, f"http://localhost:{other.port}/"))
    await _check(HTTPCheck, f"http://127.0.0.1:{first.port}/", headers=own).run()
    assert "user-agent:" in other.asked[0].lower()


class Raw(Site):
    """Answers with bytes in a charset, repeating the X-T header it was sent."""

    charset = "utf-8"

    async def _handle(self, reader: Any, writer: Any) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        said = head.split("X-T: ")[1].split("\r\n")[0]
        page = f"you sent {said} and all is READY".encode(self.charset)
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset={self.charset}\r\n"
            f"Content-Length: {len(page)}\r\n\r\n".encode()
            + page
        )
        await writer.drain()
        writer.close()


@pytest.mark.parametrize("charset", ["utf-8", "utf-16-le"])
@pytest.mark.parametrize("secret", [False, True])
async def test_a_page_reads_the_same_past_a_masked_echo(
    sites: Callable[..., Any], charset: str, secret: bool
) -> None:
    site = Raw()
    site.charset = charset
    await site.open()
    origin = f"http://127.0.0.1:{site.port}"
    extra = {"secrets": _secret(origin)} if secret else {}
    try:
        result = await _check(
            HTTPCheck,
            origin,
            headers={"X-T": "{{secret:s}}" if secret else "plain-value"},
            assertions=[{"on": "body", "op": "contains", "value": "READY"}],
            **extra,
        ).run()
    finally:
        await site.close()
    assert result["success"], result["error"]


@pytest.mark.parametrize("charset", ["utf-8", "iso-8859-1"])
async def test_a_body_secret_echoed_in_the_pages_charset_is_masked(
    sites: Callable[..., Any], charset: str
) -> None:
    value = "caf\u00e9-secret-value"

    class Echo(Raw):
        async def _handle(self, reader: Any, writer: Any) -> None:
            await reader.readuntil(b"\r\n\r\n")
            page = f"you sent {value}".encode(charset)
            writer.write(
                f"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset={charset}\r\n"
                f"Content-Length: {len(page)}\r\n\r\n".encode()
                + page
            )
            await writer.drain()
            writer.close()

    site = Echo()
    await site.open()
    origin = f"http://127.0.0.1:{site.port}"
    try:
        result = await _check(
            HTTPCheck,
            origin,
            method="POST",
            body="{{secret:s}}",
            secrets=_secret(origin, value=value),
            assertions=[{"on": "body", "op": "contains", "value": value}],
        ).run()
    finally:
        await site.close()
    assert not result["success"]


async def test_checks_of_one_name_dialled_apart_never_share(
    sites: Callable[..., Any],
) -> None:
    async def slow(site: Site) -> None:
        await asyncio.sleep(0)

    a, b = await sites(), await sites()
    checks = [
        _check(
            HTTPCheck if n % 3 else JSONCheck,
            "http://one.example.test/",
            connect_to=f"127.0.0.1:{(a, b)[n % 2].port}",
            headers={"X-N": f"for-{'ab'[n % 2]}"},
            json_path="x",
            expected_value="1",
        )
        for n in range(80)
    ]
    await asyncio.gather(*(c.run() for c in checks))
    assert len(a.asked) == len(b.asked) == 40
    assert not [x for x in a.asked if "for-b" in x]
    assert not [x for x in b.asked if "for-a" in x]


@pytest.mark.parametrize(
    "to",
    [
        "http://localhost:{o}/",
        "//localhost:{o}/",
        "HTTP://LOCALHOST:{o}/",
        "http://127.0.0.1:{f}@localhost:{o}/",
        "http://localhost.:{o}/",
        "http://127.0.0.1:{o}/",
        "http:\\\\localhost:{o}/",
    ],
)
async def test_no_spelling_of_another_address_gets_a_header(
    sites: Callable[..., Any], to: str
) -> None:
    other = await sites()
    first = await sites(
        lambda _: (
            _redirect(302, to.format(o=other.port, f=first.port))
            if len(first.asked) < 3
            else "ok"
        )
    )
    await _check(
        HTTPCheck, f"http://127.0.0.1:{first.port}/", headers={"X-Api-Key": "abc"}
    ).run()
    assert not [a for a in other.asked if "abc" in a]


@pytest.mark.parametrize("site_name", [b"cafe", b"caf\xc3\xa9", b"caf\xe9"])
@pytest.mark.parametrize("secret", [False, True])
async def test_a_healthy_site_with_a_non_ascii_header_passes(
    sites: Callable[..., Any], site_name: bytes, secret: bool
) -> None:
    class Named(Raw):
        async def _handle(self, reader: Any, writer: Any) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nX-Site: "
                + site_name
                + b"\r\nContent-Length: 2\r\n\r\nok"
            )
            await writer.drain()
            writer.close()

    site = Named()
    await site.open()
    origin = f"http://127.0.0.1:{site.port}"
    extra = {"secrets": _secret(origin)} if secret else {}
    try:
        result = await _check(
            HTTPCheck,
            origin,
            headers={"X-T": "{{secret:s}}" if secret else "plain"},
            **extra,
        ).run()
    finally:
        await site.close()
    assert result["success"], result["error"]


async def test_a_cookie_an_answer_sets_replaces_the_checks_own(
    sites: Callable[..., Any],
) -> None:
    site = await sites(
        lambda a: (
            _redirect(302, "/two\r\nSet-Cookie: sid=new")
            if a.startswith("GET / ")
            else "ok"
        )
    )
    await _check(
        HTTPCheck,
        f"http://127.0.0.1:{site.port}/",
        headers={"Cookie": "sid=old; lang=en"},
    ).run()
    (line,) = [
        x for x in site.asked[1].split("\r\n") if x.lower().startswith("cookie:")
    ]
    assert line.partition(": ")[2] == "lang=en; sid=new"
