"""An https check asks the server for its target's name as a certificate has it: without
the dot a fully qualified name may end in. Asked for with it, a server that holds several
certificates presents another, and none matches."""

from __future__ import annotations

import asyncio
import ssl
from pathlib import Path

import pytest
from app.checks.http import HTTPCheck
from test_ssrf_vetted_address_attacks import (
    _b,
    _cfg,
    _closing,
    _ok_handler,
    _tls_context,
    answers,
    fresh_clients,
)

pytestmark = pytest.mark.unit

__all__ = ["answers", "fresh_clients"]


@pytest.mark.parametrize("host", ["shop.test", "shop.test."])
async def test_the_request_and_the_certificate_read_name_it_without_the_dot(
    answers: dict[str, list[str]], host: str, tmp_path: Path
) -> None:
    asked: list[str | None] = []

    def named(_: ssl.SSLObject, name: str | None, __: ssl.SSLContext) -> None:
        asked.append(name)

    context = _tls_context(tmp_path)
    context.sni_callback = named
    server = await asyncio.start_server(_ok_handler, "127.0.0.1", 0, ssl=context)
    port = server.sockets[0].getsockname()[1]
    answers[host] = ["127.0.0.1"]
    target = f"https://{host}:{port}/"
    async with _closing(server):
        result = await _b(HTTPCheck(_cfg(target=target, verify_ssl=False)).run())

    assert result["metrics"]["response"]["ssl_certificate"], result
    # The request's connection, then the certificate read's.
    assert asked == ["shop.test", "shop.test"]
