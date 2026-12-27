"""Where an http check connects, and how long the mask takes. Loopback only."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import pytest
from app.checks import _ssrf_http
from app.checks.base import CheckConfigError
from app.checks.http import HTTPCheck
from test_request_is_sent_where_it_says import Raw
from test_request_settings import _check, _redirect, _secret, sites

__all__ = ["sites"]


@pytest.mark.parametrize(
    "address",
    [
        "2852039166:80",
        "0xa9fea9fe:80",
        "169.254.43518:80",
        "0251.0376.0251.0376:80",
        "[::ffff:169.254.169.254]:80",
        "[64:ff9b::a9fe:a9fe]:80",
        "[2002:a9fe:a9fe::]:80",
        "169.254.169.254.:80",
    ],
)
async def test_no_spelling_of_the_metadata_address_is_dialled(address: str) -> None:
    try:
        result = await _check(
            HTTPCheck, "http://site.example.test/", connect_to=address
        ).run()
    except CheckConfigError:
        return
    assert not result["success"]
    assert "blocked" in result["error"].lower() or "resolve" in result["error"].lower()


async def test_an_upgrade_takes_a_secret_only_where_it_may_go(
    sites: Callable[..., Any],
) -> None:
    site = await sites(lambda _: _redirect(301, "https://up.example.test/"))
    given = _secret("http://up.example.test", f"http://127.0.0.1:{site.port}")
    with pytest.raises(CheckConfigError, match="may not be sent to https"):
        await _check(
            HTTPCheck,
            "http://up.example.test/",
            connect_to=f"127.0.0.1:{site.port}",
            headers={"X-T": "{{secret:s}}"},
            secrets=given,
        ).run()


async def test_a_downgrade_drops_the_headers(
    sites: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lookup(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr(_ssrf_http, "lookup_allowed_addresses", lookup)
    # Another port of the same name is another address too.
    other = await sites()
    first = await sites(
        lambda _: _redirect(302, f"http://one.example.test:{other.port}/")
    )
    await _check(
        HTTPCheck,
        f"http://one.example.test:{first.port}/",
        headers={"X-Api-Key": "abc"},
    ).run()
    assert other.asked
    assert "abc" not in other.asked[0]


async def test_masking_a_large_answer_holds_nothing_up() -> None:
    page = b"\0a" * (15 << 20)

    class Large(Raw):
        async def _handle(self, reader: Any, writer: Any) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(page) + page
            )
            await writer.drain()
            writer.close()

    site = Large()
    await site.open()
    origin = f"http://127.0.0.1:{site.port}"
    longest, stop = 0.0, False

    async def beat() -> None:
        nonlocal longest
        while not stop:
            begun = time.monotonic()
            await asyncio.sleep(0.001)
            longest = max(longest, time.monotonic() - begun)

    beating = asyncio.create_task(beat())
    begun = time.monotonic()
    try:
        result = await _check(
            HTTPCheck,
            origin,
            headers={"X-T": "{{secret:s}}"},
            secrets=_secret(origin),
            timeout=30,
        ).run()
    finally:
        stop = True
        await beating
        await site.close()
    took = time.monotonic() - begun
    assert result["success"], result["error"]
    assert (took < 20, longest < 1) == (True, True), (took, longest)
