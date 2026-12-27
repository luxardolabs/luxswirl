"""A check's secret on a move to https: it arrives where the certificate proves the name,
and no spelling of a redirect takes it elsewhere."""

from __future__ import annotations

import asyncio
import fcntl
import json
import ssl
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.checks import _ssrf_policy
from app.checks.http import HTTPCheck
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
HOST = "a.example.test"
BOTH = (f"http://{HOST}", f"https://{HOST}")


@pytest.fixture(autouse=True)
def _ports() -> Iterator[None]:
    with open(Path(tempfile.gettempdir()) / "ports-80-and-443.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield


async def _serve(site: Site, port: int, tls: ssl.SSLContext | None, ip: str) -> Any:
    return await asyncio.start_server(site._handle, ip, port, ssl=tls)


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    plain: Callable[[str], str],
    tls: Callable[[str], str] | None = None,
    *,
    target: str = f"http://{HOST}/",
    ip: str = "127.0.0.1",
    cert: str = HOST,
    trusted: bool = True,
    **config: Any,
) -> tuple[Any, Site, Site]:
    context = _certificate(tmp_path, cert, 40)
    pem = str(tmp_path / f"{cert}.pem")
    real = httpx.create_ssl_context

    def trusting(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        made = real(*args, **kwargs)
        if trusted and made.verify_mode != ssl.CERT_NONE:
            made.load_verify_locations(pem)
        return made

    monkeypatch.setattr(httpx, "create_ssl_context", trusting)
    monkeypatch.setattr(_ssrf_policy, "_allowed_under", lambda host, block: [ip])
    first, second = Site(plain), Site(tls)
    servers = [
        await _serve(first, 80, None, ip),
        await _serve(second, 443, context, ip),
    ]
    try:
        result = await _check(HTTPCheck, target, **config).run()
    except Exception as e:
        result = {"success": False, "raised": repr(e)}
    finally:
        for each in servers:
            each.close()
            each.close_clients()
    return result, first, second


CARRIES = {"headers": {"X-T": "{{secret:s}}"}}


@pytest.mark.parametrize("trusted", [True, False])
async def test_verified_upgrade(
    sites: Any, monkeypatch: Any, tmp_path: Path, trusted: bool
) -> None:
    result, _, tls = await _run(
        monkeypatch,
        tmp_path,
        lambda _: _redirect(301, f"https://{HOST}/"),
        trusted=trusted,
        secrets=_secret(*BOTH),
        **CARRIES,
    )
    assert result["success"] is trusted, result
    assert any(VALUE in a for a in tls.asked) is trusted


async def test_wrong_name_on_the_certificate(
    sites: Any, monkeypatch: Any, tmp_path: Path
) -> None:
    result, _, tls = await _run(
        monkeypatch,
        tmp_path,
        lambda _: _redirect(301, f"https://{HOST}/"),
        cert="b.example.test",
        secrets=_secret(*BOTH),
        **CARRIES,
    )
    assert not result["success"]
    assert not tls.asked


@pytest.mark.parametrize(
    ("to", "goes"),
    [
        (f"https://{HOST}/", True),
        (f"https://{HOST.upper()}:443/", True),
        (f"https://{HOST}./", None),
        (f"https://{HOST}:80/", False),
        (f"https://{HOST}:8443/", False),
        (f"https://x@{HOST}/", True),
        (f"https://{HOST}@evil.example.test/", False),
        (f"https://{HOST}%2eevil.example.test/", False),
        ("https://evil.example.test/", False),
        ("//evil.example.test/", False),
        (f"\\\\evil.example.test\\{HOST}", None),
    ],
)
async def test_where_an_upgrade_takes_the_value(
    sites: Any, monkeypatch: Any, tmp_path: Path, to: str, goes: bool | None
) -> None:
    result, plain, tls = await _run(
        monkeypatch,
        tmp_path,
        lambda a: _redirect(301, to) if a.startswith("GET / ") and len(a) else "ok",
        secrets=_secret(*BOTH),
        **CARRIES,
    )
    arrived = [
        a
        for a in (*plain.asked[1:], *tls.asked)
        if VALUE in a and f"\r\nhost: {HOST}" not in a.lower()
    ]
    assert not arrived, result
    if goes is not None:
        assert any(VALUE in a for a in tls.asked) is goes, result
    assert VALUE not in json.dumps(result)


@pytest.mark.parametrize(
    ("then", "arrives"),
    [
        (f"http://{HOST}/back", True),
        (f"https://{HOST}/two", True),
        ("https://evil.example.test/", False),
        (f"https://{HOST}:80/", False),
    ],
)
async def test_a_second_redirect(
    sites: Any, monkeypatch: Any, tmp_path: Path, then: str, arrives: bool
) -> None:
    result, plain, tls = await _run(
        monkeypatch,
        tmp_path,
        lambda a: _redirect(301, f"https://{HOST}/") if a.startswith("GET / ") else "k",
        lambda a: _redirect(302, then) if a.startswith("GET / ") else "ok",
        secrets=_secret(*BOTH),
        **CARRIES,
    )
    assert result["success"] is arrives, result
    assert not any("evil" in a for a in (*plain.asked, *tls.asked))


@pytest.mark.parametrize(
    ("named", "ok"),
    [
        (("http://[::1]", "https://[::1]"), True),
        (("http://[0:0:0:0:0:0:0:1]", "https://[0::1]"), True),
        (("http://[::1]",), False),
    ],
)
async def test_an_ipv6_literal(
    sites: Any, monkeypatch: Any, tmp_path: Path, named: Any, ok: bool
) -> None:
    result, _, tls = await _run(
        monkeypatch,
        tmp_path,
        lambda _: _redirect(301, "https://[::1]/"),
        target="http://[::1]/",
        ip="::1",
        verify_ssl=False,
        secrets=_secret(*named, allow_unverified_tls=True),
        **CARRIES,
    )
    assert result["success"] is ok, result
    assert any(VALUE in a for a in tls.asked) is ok


async def test_connect_to_and_the_upgraded_hop(
    sites: Any, monkeypatch: Any, tmp_path: Path
) -> None:
    """The lab answers for port 80; the https hop is the name's own address."""
    lab = await sites(lambda _: _redirect(301, f"https://{HOST}/"))
    result, plain, tls = await _run(
        monkeypatch,
        tmp_path,
        lambda _: "never",
        connect_to=f"127.0.0.1:{lab.port}",
        secrets=_secret(*BOTH, f"http://127.0.0.1:{lab.port}"),
        **CARRIES,
    )
    assert result["success"], result
    assert not plain.asked
    assert VALUE in tls.asked[0]
    assert VALUE in lab.asked[0]
