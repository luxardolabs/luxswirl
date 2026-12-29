"""An email provider's mail server is held to the SSRF settings when the provider is
saved and at every send, on the address the send's own lookup vetted, with TLS still
checking the certificate against the server's name."""

from __future__ import annotations

import asyncio
import datetime
import socket
import ssl
from pathlib import Path
from typing import Any

import pytest
from app.core.exceptions import ValidationException
from app.schemas.notification_provider_schema import NotificationProviderCreate
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.settings_core_service import SettingsCoreService
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fixtures.mail import MailServer, listening
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

METADATA = "169.254.169.254"


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[list[str]]]:
    """Each name's resolver answers, in turn; the last repeats."""
    table: dict[str, list[list[str]]] = {}
    real = socket.getaddrinfo

    def fake(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in table:
            return real(host, port, *args, **kwargs)
        turns = table[host]
        addresses = turns.pop(0) if len(turns) > 1 else turns[0]
        if not addresses:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port or 0, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))
            for address in addresses
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return table


@pytest.fixture
def dialled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every address a socket was connected to."""
    seen: list[str] = []
    loop_type = asyncio.SelectorEventLoop
    real = loop_type.sock_connect

    async def spy(self: Any, sock: socket.socket, address: Any) -> None:
        seen.append(address[0])
        await real(self, sock, address)

    monkeypatch.setattr(loop_type, "sock_connect", spy)
    return seen


async def _provider(db: AsyncSession, hostname: str, port: int, **over: Any) -> Any:
    return await NotificationCoreService.create_provider(
        db,
        NotificationProviderCreate(
            provider_type="email",
            friendly_name="mail",
            config={
                "hostname": hostname,
                "port": port,
                "from_email": "swirl@example.test",
                "to_email": "ops@example.test",
                "security": "none",
                "timeout_seconds": 5,
                **over,
            },
            is_enabled=True,
            is_default_enabled=False,
        ),
    )


async def _block_private_networks(db: AsyncSession) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.update_setting(
        db, "security.block_private_networks", True
    )


@pytest.mark.parametrize("host", [METADATA, "::ffff:169.254.169.254", "meta.test"])
async def test_a_metadata_address_is_refused_on_save(
    db: AsyncSession, answers: dict[str, list[list[str]]], host: str
) -> None:
    answers["meta.test"] = [[METADATA]]
    with pytest.raises(ValidationException, match="cloud metadata"):
        await _provider(db, host, 25)


async def test_a_private_server_is_refused_on_save_only_when_blocked(
    db: AsyncSession,
) -> None:
    await _provider(db, "10.0.0.5", 25)
    await _block_private_networks(db)
    with pytest.raises(ValidationException, match="private network"):
        await _provider(db, "10.0.0.5", 25)


async def test_a_name_that_rebinds_after_the_save_gets_no_connection(
    db: AsyncSession, answers: dict[str, list[list[str]]], dialled: list[str]
) -> None:
    answers["rebind.test"] = [["192.0.2.10"], [METADATA]]
    provider = await _provider(db, "rebind.test", 25)

    sent, error = await NotificationCoreService.test_provider(provider.id)

    assert (sent, dialled) == (False, [])
    assert error is not None
    assert error.startswith("CheckTargetBlockedError: 169.254.169.254 is in the")


async def test_the_send_connects_where_its_own_lookup_vetted(
    db: AsyncSession, answers: dict[str, list[list[str]]], dialled: list[str]
) -> None:
    server = MailServer()
    answers["mail.lan"] = [["127.0.0.1"], ["127.0.0.1"], [METADATA]]
    async with listening(server) as port:
        provider = await _provider(db, "mail.lan", port)
        assert await NotificationCoreService.test_provider(provider.id) == (True, None)
    assert dialled == ["127.0.0.1"]
    assert len(server.messages) == 1


async def test_each_send_goes_by_what_the_name_answers_then(
    db: AsyncSession, answers: dict[str, list[list[str]]], dialled: list[str]
) -> None:
    """One lookup a send: what it answers is judged, and dialled."""
    server = MailServer()
    async with listening(server) as port:
        answers["mail.lan"] = [["127.0.0.1"]]
        provider = await _provider(db, "mail.lan", port)
        answers["mail.lan"] = [
            ["127.0.0.1"],
            [METADATA],
            [METADATA, "127.0.0.1"],
            ["::ffff:169.254.169.254"],
        ]
        sent = [
            (await NotificationCoreService.test_provider(provider.id))[0]
            for _ in range(4)
        ]
    assert sent == [True, False, True, False]
    assert dialled == ["127.0.0.1", "127.0.0.1"]
    assert len(server.messages) == 2


async def test_a_name_that_turns_private_is_not_dialled_where_that_is_blocked(
    db: AsyncSession, answers: dict[str, list[list[str]]], dialled: list[str]
) -> None:
    await _block_private_networks(db)
    answers["mail.lan"] = [["192.0.2.10"], ["127.0.0.1"]]
    provider = await _provider(db, "mail.lan", 25)
    sent, error = await NotificationCoreService.test_provider(provider.id)
    assert (sent, dialled) == (False, [])
    assert error is not None
    assert "127.0.0.1" in error


async def test_a_dead_address_leaves_the_next(
    db: AsyncSession, answers: dict[str, list[list[str]]], dialled: list[str]
) -> None:
    """And a refused one is passed over: a name with both is reached on the other."""
    server = MailServer()
    async with listening(server) as port:
        answers["mail.lan"] = [[METADATA, "127.0.0.9", "127.0.0.1"]]
        provider = await _provider_as_stored(db, "mail.lan", port)
        assert await NotificationCoreService.test_provider(provider.id) == (True, None)
    assert dialled == ["127.0.0.9", "127.0.0.1"]


async def _provider_as_stored(db: AsyncSession, hostname: str, port: int) -> Any:
    """One an earlier release saved, its server never judged."""
    provider = await _provider(db, "192.0.2.10", port)
    row = await NotificationCoreService.get_provider_by_id(db, provider.id)
    row.config = {**row.config, "hostname": hostname}
    await db.flush()
    return provider


async def test_a_stored_private_server_keeps_sending_until_private_networks_are_blocked(
    db: AsyncSession, dialled: list[str]
) -> None:
    server = MailServer()
    async with listening(server) as port:
        provider = await _provider_as_stored(db, "127.0.0.1", port)
        allowed = await NotificationCoreService.test_provider(provider.id)
        await _block_private_networks(db)
        refused, error = await NotificationCoreService.test_provider(provider.id)
    assert allowed == (True, None)
    assert refused is False
    assert error is not None
    assert "private network" in error
    assert dialled == ["127.0.0.1"]


@pytest.mark.parametrize(
    ("where", "said"),
    [
        ([], "SMTPConnectError (gaierror)"),
        (
            ["127.0.0.9"],
            "SMTPConnectError (ConnectionRefusedError): Connection refused",
        ),
    ],
)
async def test_a_server_that_cannot_be_reached_is_told_as_before(
    db: AsyncSession,
    answers: dict[str, list[list[str]]],
    where: list[str],
    said: str,
) -> None:
    answers["gone.test"] = [where]
    provider = await _provider(db, "gone.test", 9)
    assert await NotificationCoreService.test_provider(provider.id) == (False, said)


def _certificate(directory: Path, name: str) -> Path:
    """A self-signed certificate for `name`, and its key, in one file."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    made = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    path = directory / "server.pem"
    path.write_bytes(
        made.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path


DROPS = "2001:db8::1"


@pytest.mark.parametrize("security", ["none", "ssl"])
@pytest.mark.parametrize(
    ("where", "tried"),
    [
        (["::1"], ["::1"]),
        (["::1", "127.0.0.1"], ["::1"]),
        (["127.0.0.9", "::1"], ["127.0.0.9", "::1"]),
        ([DROPS, "127.0.0.9", "::1"], [DROPS, "127.0.0.9", "::1"]),
    ],
    ids=["ipv6", "both", "dead-first", "dropping-first"],
)
async def test_a_server_of_several_addresses_is_reached_on_one_that_answers(
    db: AsyncSession,
    answers: dict[str, list[list[str]]],
    dialled: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: list[str],
    tried: list[str],
    security: str,
) -> None:
    loop_type = asyncio.SelectorEventLoop
    real = loop_type.sock_connect

    async def drop(self: Any, sock: socket.socket, address: Any) -> None:
        if address[0] == DROPS:
            dialled.append(DROPS)
            await asyncio.sleep(60)
        await real(self, sock, address)

    monkeypatch.setattr(loop_type, "sock_connect", drop)
    pem = _certificate(tmp_path, "mail.lan")
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(pem)
    server = MailServer()
    answers["mail.lan"] = [where]
    tls = context if security == "ssl" else None
    async with listening(server, ssl=tls, host="::1") as port:
        provider = await _provider(db, "mail.lan", port, security=security)
        assert await NotificationCoreService.test_provider(provider.id) == (True, None)
    assert dialled == tried
    assert len(server.messages) == 1


@pytest.mark.parametrize("security", ["ssl", "starttls"])
@pytest.mark.parametrize("name", ["mail.lan", "other.lan"])
async def test_tls_still_checks_the_name_not_the_address(
    db: AsyncSession,
    answers: dict[str, list[list[str]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    security: str,
    name: str,
) -> None:
    pem = _certificate(tmp_path, name)
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(pem)
    server = MailServer()

    async def upgraded(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        """Plain until STARTTLS, then the mail server over TLS."""
        w.write(b"220 test\r\n")
        while line := (await r.readline()).decode():
            if line.upper().startswith("STARTTLS"):
                w.write(b"220 go\r\n")
                await w.drain()
                try:
                    await w.start_tls(context)
                except ssl.SSLError, ConnectionError:
                    return
                await server(r, w, greets=False)
                return
            w.write(b"250-test\r\n250 STARTTLS\r\n")
            await w.drain()

    answers["mail.lan"] = [["127.0.0.1"]]
    tls = context if security == "ssl" else None
    handler = server if security == "ssl" else upgraded
    async with listening(handler, ssl=tls) as port:
        provider = await _provider(db, "mail.lan", port, security=security)
        sent, error = await NotificationCoreService.test_provider(provider.id)
    if name == "mail.lan":
        assert (sent, error) == (True, None)
    else:
        assert sent is False
        assert error is not None
        assert "SSLCertVerificationError" in error
        assert server.messages == []
