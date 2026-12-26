"""A tcp check with TLS finishes a handshake on the port it opened and reports the
certificate, whoever signed it and whether or not it has expired."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.agent.check_manager import CheckManager
from app.checks import tcp
from app.checks._certificate import certificate_details
from app.checks.tcp import TCPCheck
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_TCP_TLS
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from test_check_ends_at_its_timeout import _executor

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


def _check(port: int, host: str = "127.0.0.1", **config: Any) -> TCPCheck:
    return TCPCheck(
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
    )


async def _run(port: int, host: str = "127.0.0.1", **config: Any) -> dict[str, Any]:
    return await _check(port, host, **config).run()


async def _reported(port: int, **config: Any) -> dict[str, Any]:
    """The result as the agent reports it: the executor holds the run to its timeout."""
    executor = _executor()
    await executor.run_check(_check(port, name="c", interval=60, **config))
    result: dict[str, Any] = executor.result_queue.get_nowait()
    return result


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


@pytest.mark.parametrize("host", ["broker.test", "broker.test."])
async def test_the_server_is_asked_for_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str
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
        named = await _run(port, host=host)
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
        (_silent, "handshake did not finish"),
        (_hangs_up, "closed the connection"),
    ],
    ids=["plain", "silent", "hangs-up"],
)
async def test_a_port_without_tls_fails_saying_so(handler: Handler, says: str) -> None:
    async with _listening(handler) as port:
        result = await asyncio.wait_for(_reported(port, timeout=0.5), 5)
    assert result["success"] is False
    assert says in result["error"], result["error"]
    assert result["error_kind"] == "tls_error"


@contextlib.contextmanager
def _never_says_goodbye(context: ssl.SSLContext) -> Iterator[int]:
    """A TLS server that finishes the handshake, then neither reads nor closes."""
    stop = threading.Event()
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def serve() -> None:
            accepted, _ = listener.accept()
            with accepted, context.wrap_socket(accepted, server_side=True):
                stop.wait(20)

        serving = threading.Thread(target=serve, daemon=True)
        serving.start()
        try:
            yield listener.getsockname()[1]
        finally:
            stop.set()
            serving.join(5)


async def test_a_server_that_never_says_goodbye_is_up(tmp_path: Path) -> None:
    context = _server_context(tmp_path, datetime.now(UTC) + timedelta(days=9))
    with _never_says_goodbye(context) as port:
        result = await _reported(port, timeout=0.8)
    assert result["success"] is True, result
    assert result["metrics"]["response"]["ssl_certificate"]["subject"] == "broker.test"


def test_every_handshake_shares_one_context_without_the_systems_cas() -> None:
    """Loading them for each took 10 ms of the event loop."""
    assert tcp._any_certificate() is tcp._any_certificate()
    assert tcp._any_certificate().cert_store_stats()["x509"] == 0


def test_a_certificate_of_an_odd_version_cannot_be_read(tmp_path: Path) -> None:
    """One an old device presents: what is raised is what the check says it of."""
    _server_context(tmp_path, datetime.now(UTC) + timedelta(days=9))
    pem = (tmp_path / "server.pem").read_text()
    der = ssl.PEM_cert_to_DER_cert(pem[pem.index("-----BEGIN CERTIFICATE") :])
    assert certificate_details(der, "h")["subject"] == "broker.test"
    odd = der.replace(b"\xa0\x03\x02\x01\x02", b"\xa0\x03\x02\x01\x01", 1)
    with pytest.raises(ValueError, match="version"):
        certificate_details(odd, "h")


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
