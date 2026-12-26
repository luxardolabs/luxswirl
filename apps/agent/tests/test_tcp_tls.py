"""A tcp check with TLS finishes a handshake on the port it opened and reports the
certificate, whoever signed it and whether or not it has expired."""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.agent.check_manager import CheckManager
from app.checks import tcp
from app.checks.tcp import TCPCheck
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_TCP_TLS
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

pytestmark = pytest.mark.unit

type Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


def _server_context(folder: Path, expires: datetime) -> ssl.SSLContext:
    """TLS with a certificate broker.test signed for itself."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "broker.test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(expires - timedelta(days=90))
        .not_valid_after(expires)
        .sign(key, hashes.SHA256())
    )
    pem = folder / "server.pem"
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


async def _greet(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.close()


@asynccontextmanager
async def _listening(
    handler: Handler = _greet, context: ssl.SSLContext | None = None
) -> AsyncIterator[int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=context)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


async def _run(port: int, host: str = "127.0.0.1", **config: Any) -> dict[str, Any]:
    return await TCPCheck(
        {
            "check_id": "c",
            "name": "broker",
            "check_type": "tcp",
            "target": host,
            "port": port,
            "timeout": 2,
            "tls": True,
            **config,
        }
    ).run()


@pytest.mark.parametrize("days", [30, -3], ids=["valid", "expired"])
async def test_any_certificate_passes_and_is_reported(
    tmp_path: Path, days: int
) -> None:
    expires = datetime.now(UTC).replace(microsecond=0) + timedelta(days=days)
    async with _listening(context=_server_context(tmp_path, expires)) as port:
        result = await _run(port)

    assert result["success"] is True, result
    certificate = result["metrics"]["response"]["ssl_certificate"]
    assert certificate["subject"] == certificate["issuer"] == "broker.test"
    assert certificate["expiration_date"] == expires.strftime("%b %d %H:%M:%S %Y GMT")
    assert result["metrics"]["tcp"]["tls_version"].startswith("TLSv1.")
    assert result["metrics"]["tcp"]["tls_ms"] > 0


async def test_the_server_is_asked_for_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    look_up = tcp._timed_lookup
    monkeypatch.setattr(
        tcp, "_timed_lookup", lambda _, port: look_up("127.0.0.1", port)
    )
    asked: list[str | None] = []
    context = _server_context(tmp_path, datetime.now(UTC) + timedelta(days=9))

    def note(_: ssl.SSLObject, name: str | None, __: ssl.SSLContext) -> None:
        asked.append(name)

    context.sni_callback = note
    async with _listening(context=context) as port:
        await _run(port)
        named = await _run(port, host="broker.test")
    assert named["success"] is True, named
    # No name is sent for an address.
    assert asked == [None, "broker.test"]


async def test_without_tls_nothing_is_said_on_the_port() -> None:
    got: list[bytes] = []

    async def listen(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        got.append(await reader.read(100))
        writer.close()

    async with _listening(listen) as port:
        result = await _run(port, tls=False)
        await asyncio.sleep(0.05)
    assert result["success"] is True
    assert "response" not in result.get("metrics", {})
    assert got == [b""]


async def _plain(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read(10)
    writer.write(b"220 mail.test ESMTP ready\r\n")
    await writer.drain()
    writer.close()


async def _silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read(-1)
    writer.close()


async def _hangs_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read(10)
    writer.transport.abort()


@pytest.mark.parametrize(
    ("handler", "says"),
    [
        (_plain, "does not speak TLS"),
        (_silent, "handshake took over"),
        (_hangs_up, "closed the connection"),
    ],
    ids=["plain", "silent", "hangs-up"],
)
async def test_a_port_without_tls_fails_saying_so(handler: Handler, says: str) -> None:
    async with _listening(handler) as port:
        result = await asyncio.wait_for(_run(port, timeout=0.3), 5)
    assert result["success"] is False
    assert says in result["error"], result["error"]
    assert result["error_kind"] == "tls_error"


async def test_a_closed_port_is_refused_as_before() -> None:
    async with _listening() as port:
        pass
    result = await _run(port)
    assert result["error_kind"] == "connection_refused"


def test_the_setting_reaches_the_check_and_the_agent_says_it_can(
    tmp_path: Path,
) -> None:
    assert FEATURE_TCP_TLS in AGENT_FEATURES
    manager = CheckManager(
        config={},
        cache_file=tmp_path / "c",
        credentials=None,
        on_orphaned_agent=None,
    )
    manager.register_check_type("tcp", tcp.TCPCheck)
    served = {"id": "1", "display_name": "b", "check_type": "tcp", "target": "h:1"}
    for sent, tls in ((True, True), (False, False), (None, False)):
        check = manager._load_check({**served, "tls": sent})
        assert check is not None
        assert check.config["tls"] is tls
