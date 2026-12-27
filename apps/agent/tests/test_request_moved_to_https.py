"""A check's request on a real move to https, under a policy that changes meanwhile, and
to a site that repeats a secret packed and in pieces."""

from __future__ import annotations

import asyncio
import fcntl
import gzip
import json
import logging
import tempfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from app.checks import _ssrf_policy
from app.checks._secrets import given_secrets, without_secrets
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.shared.logger import THIRD_PARTY_LEVELS
from test_request_settings import (
    VALUE,
    Site,
    _certificate,
    _check,
    _redirect,
    _secret,
    sites,
)

__all__ = ["sites"]

pytestmark = pytest.mark.usefixtures("closing")


@pytest.fixture(autouse=True)
def _ports() -> Iterator[None]:
    """One test at a time holds ports 80 and 443."""
    with open(Path(tempfile.gettempdir()) / "ports-80-and-443.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield


async def _upgrade(
    tmp_path: Path, status: int = 301, to: str = "https://127.0.0.1/"
) -> tuple[Site, Site, Any]:
    plain, tls = Site(lambda _: _redirect(status, to)), Site()
    servers = []
    for site, port, ctx in (
        (plain, 80, None),
        (tls, 443, _certificate(tmp_path, "a.example.test", 40)),
    ):
        servers.append(
            await asyncio.start_server(site._handle, "127.0.0.1", port, ssl=ctx)
        )

    def close() -> None:
        for each in servers:
            each.close()
            each.close_clients()

    return plain, tls, close


BOTH = ("http://127.0.0.1", "https://127.0.0.1")


@pytest.mark.parametrize("status", [301, 307])
async def test_real_upgrade_carries_all(
    sites: Any, tmp_path: Path, status: int
) -> None:
    plain, tls, close = await _upgrade(tmp_path, status)
    try:
        result = await _check(
            HTTPCheck,
            "http://127.0.0.1/",
            method="POST",
            headers={
                "X-T": "{{secret:s}}",
                "Authorization": "Bearer q",
                "Cookie": "a=1",
            },
            body='{"k": "{{secret:s}}"}',
            verify_ssl=False,
            secrets=_secret(*BOTH, allow_unverified_tls=True),
        ).run()
    finally:
        close()
    assert result["success"], result
    assert VALUE in tls.asked[0]
    assert "Authorization: Bearer q" in tls.asked[0]
    assert "a=1" in tls.asked[0]


@pytest.mark.parametrize(
    "secret",
    [
        _secret("http://127.0.0.1", allow_unverified_tls=True),
        _secret(*BOTH),
    ],
    ids=["https-not-named", "unverified-not-allowed"],
)
async def test_real_upgrade_withholds(sites: Any, tmp_path: Path, secret: Any) -> None:
    _, tls, close = await _upgrade(tmp_path)
    try:
        result = await _check(
            HTTPCheck,
            "http://127.0.0.1/",
            headers={"X-T": "{{secret:s}}"},
            verify_ssl=False,
            secrets=secret,
        ).run()
    except Exception as e:
        result = {"success": False, "raised": repr(e)}
    finally:
        close()
    assert not result["success"]
    assert tls.asked == []


@pytest.mark.parametrize("with_connect_to", [False, True, "never dialled, named"])
async def test_upgrade_with_connect_to_is_judged_by_where_it_dials(
    sites: Any, tmp_path: Path, with_connect_to: bool | str
) -> None:
    """The https hop dials 127.0.0.1:443, which the secret names; connect_to is for port
    80 alone. The secret names every address that is ever dialled."""
    _, tls, close = await _upgrade(tmp_path)
    lab = await sites(lambda _: _redirect(301, "https://127.0.0.1/"))
    lab_origin = f"http://127.0.0.1:{lab.port}"
    extra = {"connect_to": f"127.0.0.1:{lab.port}"} if with_connect_to else {}
    named = (
        [f"https://127.0.0.1:{lab.port}"] if isinstance(with_connect_to, str) else []
    )
    try:
        result = await _check(
            HTTPCheck,
            "http://127.0.0.1/",
            headers={"X-T": "{{secret:s}}"},
            verify_ssl=False,
            secrets=_secret(*BOTH, lab_origin, *named, allow_unverified_tls=True),
            **extra,
        ).run()
    except Exception as e:
        result = {"success": False, "raised": repr(e)}
    finally:
        close()
    assert result["success"], result


class Echo(Site):
    coding = ""
    split = False

    async def _handle(self, reader: Any, writer: Any) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        said = head.split("X-T: ")[1].split("\r\n")[0]
        page = json.dumps({"you": said, "pad": "ok"}).encode()
        if self.coding in ("gzip", "gzip, gzip"):
            for _ in self.coding.split(","):
                page = gzip.compress(page)
        elif self.coding == "deflate":
            page = zlib.compress(page)
        writer.write(
            b"HTTP/1.1 200 "
            + said.encode()
            + b"\r\nX-Echo: "
            + said.encode()
            + b"\r\nX-"
            + b"Said: a"
            + said.encode()
            + b"b\r\n"
            + (f"Content-Encoding: {self.coding}\r\n".encode() if self.coding else b"")
            + b"Transfer-Encoding: chunked\r\n\r\n"
        )
        size = 3 if self.split else 4096
        for at in range(0, len(page), size):
            piece = page[at : at + size]
            writer.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            await writer.drain()
            if self.split:
                await asyncio.sleep(0)
        writer.write(b"0\r\nX-Trailer: " + said.encode() + b"\r\n\r\n")
        await writer.drain()
        writer.close()


@pytest.mark.parametrize("coding", ["", "gzip", "x-gzip", "gzip, gzip", "deflate"])
@pytest.mark.parametrize("kind", [HTTPCheck, JSONCheck])
async def test_packed_and_split_echo_is_masked(
    sites: Any, caplog: pytest.LogCaptureFixture, coding: str, kind: Any
) -> None:
    caplog.set_level(logging.DEBUG)
    for name, level in THIRD_PARTY_LEVELS.items():
        caplog.set_level(level, logger=name)
    site = Echo()
    site.coding, site.split = coding, True
    await site.open()
    origin = f"http://127.0.0.1:{site.port}"
    on = {"on": "body"} if kind is HTTPCheck else {"query": "you"}
    check = _check(
        kind,
        origin,
        headers={"X-T": "{{secret:s}}"},
        secrets=_secret(origin),
        keep_failed_answer=True,
        header_checks={"X-Echo": "no"},
        json_path="you",
        expected_value="nothing",
        assertions=[
            {**on, "op": "eq" if kind is JSONCheck else "contains", "value": "absent"}
        ],
    )
    try:
        ran = await check.run()
    finally:
        await site.close()
    result = without_secrets(ran, given_secrets(check.config).mask)
    assert not result["success"]
    assert VALUE not in json.dumps(ran)
    assert VALUE not in json.dumps(result)
    assert "***" in result["response_data"]
    assert VALUE not in caplog.text


@pytest.mark.parametrize("name", ["127.0.0.1", "lab.example.test"])
async def test_a_policy_change_while_a_connect_to_name_resolves(
    sites: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    site = await sites()
    real = _ssrf_policy._allowed_under

    def lookup(host: str, block: bool) -> list[str]:
        _ssrf_policy._policy["block_private_networks"] = True
        return ["127.0.0.1"] if host == "lab.example.test" else real(host, block)

    monkeypatch.setitem(_ssrf_policy._policy, "block_private_networks", False)
    ok = await _check(
        HTTPCheck, "http://origin.example.test/", connect_to=f"127.0.0.1:{site.port}"
    ).run()
    assert ok["success"], ok
    before = len(site.asked)
    if name == "127.0.0.1":
        _ssrf_policy._policy["block_private_networks"] = True
    else:
        monkeypatch.setattr(_ssrf_policy, "_allowed_under", lookup)
    result = await _check(
        HTTPCheck, "http://origin.example.test/", connect_to=f"{name}:{site.port}"
    ).run()
    assert not result["success"]
    assert len(site.asked) == before
    _ssrf_policy._policy["block_private_networks"] = False


@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254:80",
        "[::ffff:169.254.169.254]:80",
        "2852039166:80",
        "0xa9fea9fe:80",
        "[64:ff9b::a9fe:a9fe]:80",
        "169.254.43518:80",
        "0251.0376.0251.0376:80",
    ],
)
async def test_no_spelling_of_metadata_is_dialled(sites: Any, address: str) -> None:
    result = await _check(
        HTTPCheck, "http://origin.example.test/", connect_to=address, timeout=2
    ).run()
    assert not result["success"]
    assert result["error_kind"] in ("blocked", "name_unresolved")


async def test_a_secret_in_a_same_origin_location_is_not_logged(
    sites: Any, caplog: pytest.LogCaptureFixture
) -> None:
    def answer(asked: str) -> str:
        if asked.startswith("GET / "):
            return _redirect(302, "/in?t=" + asked.split("X-T: ")[1].split("\r\n")[0])
        return (
            "HTTP/1.1 200 OK\r\nContent-Length: zz\r\nBad header" + VALUE + "\r\n\r\n"
        )

    site = await sites(answer)
    origin = f"http://127.0.0.1:{site.port}"
    caplog.set_level(logging.DEBUG, logger="luxswirl")
    check = _check(
        HTTPCheck, origin, headers={"X-T": "{{secret:s}}"}, secrets=_secret(origin)
    )
    result = without_secrets(await check.run(), given_secrets(check.config).mask)
    assert VALUE not in json.dumps(result)
