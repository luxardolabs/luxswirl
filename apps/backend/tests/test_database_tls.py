"""DATABASE__TLS: every connection to the database is encrypted and its certificate
verified, and a server that is another, or offers no TLS, hears no login. Asked of a
server that speaks PostgreSQL's first messages alone and keeps what it was told."""

from __future__ import annotations

import asyncio
import datetime
import gc
import os
import ssl
import struct
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NamedTuple

import pytest
from app.core.config import DatabaseSettings, settings
from app.core.database_tls import what_is_missing
from app.crud.timescale_update_crud import TimescaleUpdateCRUD
from app.db.database import one_off_connection
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import ValidationError

_SSL_REQUEST = 80877103
# No such database: of a password refused, the driver tries again without TLS.
_NOBODY = b"SFATAL\0C3D000\0Mthe login came this far\0\0"


@pytest.fixture(scope="module", autouse=True)
def _no_engine_outlives_these() -> Iterator[None]:
    """A sign-in that fails keeps its engine, closed as it is, in the error's own frames.
    The suite ends by asking which engines there are, so those go here."""
    yield
    gc.collect()


class Authority(NamedTuple):
    """One made as `openssl req -x509` makes it, with no key usage in it."""

    key: ec.EllipticCurvePrivateKey
    certificate: x509.Certificate

    @classmethod
    def make(cls, name: str) -> Authority:
        key = ec.generate_private_key(ec.SECP256R1())
        return cls(key, _certificate(name, key, name, key, ca=True))

    def file(self, at: Path) -> str:
        at.write_bytes(self.certificate.public_bytes(serialization.Encoding.PEM))
        return str(at)

    def signs(self, name: str, at: Path) -> ssl.SSLContext:
        """What a server of that name offers TLS with."""
        key = ec.generate_private_key(ec.SECP256R1())
        issuer = self.certificate.subject.rfc4514_string().removeprefix("CN=")
        made = _certificate(name, key, issuer, self.key, ca=False)
        at.write_bytes(
            made.public_bytes(serialization.Encoding.PEM)
            + key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        offered = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        offered.load_cert_chain(at)
        return offered


def _certificate(
    name: str,
    key: ec.EllipticCurvePrivateKey,
    issuer: str,
    issuer_key: ec.EllipticCurvePrivateKey,
    *,
    ca: bool,
) -> x509.Certificate:
    now = datetime.datetime.now(datetime.UTC)

    def named(common: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])

    return (
        x509.CertificateBuilder()
        .subject_name(named(name))
        .issuer_name(named(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False
        )
        .sign(issuer_key, hashes.SHA256())
    )


class Heard(NamedTuple):
    """What a server was told: each login that began, and whether it was encrypted."""

    port: int
    logins: list[bool]


@asynccontextmanager
async def postgres(tls: ssl.SSLContext | None) -> AsyncIterator[Heard]:
    """A server that offers `tls`, or none, and lets nobody in."""
    logins: list[bool] = []

    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        encrypted = False
        try:
            size, code = struct.unpack("!ii", await reader.readexactly(8))
            if code == _SSL_REQUEST:
                writer.write(b"N" if tls is None else b"S")
                await writer.drain()
                if tls is not None:
                    await writer.start_tls(tls)
                    encrypted = True
                size, code = struct.unpack("!ii", await reader.readexactly(8))
            await reader.readexactly(size - 8)
            logins.append(encrypted)
            writer.write(b"E" + struct.pack("!i", len(_NOBODY) + 4) + _NOBODY)
            await writer.drain()
        except OSError, asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    async with server:
        yield Heard(server.sockets[0].getsockname()[1], logins)


async def _session(url: str) -> None:
    async with one_off_connection(url, as_superuser=True):
        pass


# Each way that LuxSwirl connects at an address it is given.
ways = pytest.mark.parametrize("connect", [_session, TimescaleUpdateCRUD.update])
Connect = Callable[[str], Awaitable[None]]


def _asks(monkeypatch: pytest.MonkeyPatch, *, tls: bool, ca: str = "") -> None:
    monkeypatch.setattr(settings.database, "tls", tls)
    monkeypatch.setattr(settings.database, "tls_ca_file", ca)


def _at(port: int, options: str = "") -> str:
    return f"postgresql+asyncpg://luxswirl:pw@localhost:{port}/luxswirl{options}"


@ways
async def test_a_certificate_of_that_authority_and_name_is_signed_in_over(
    connect: Connect, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ours = Authority.make("ours")
    _asks(monkeypatch, tls=True, ca=ours.file(tmp_path / "ca.pem"))

    async with postgres(ours.signs("localhost", tmp_path / "server.pem")) as heard:
        with pytest.raises(Exception, match="the login came this far"):
            await connect(_at(heard.port))

    assert heard.logins == [True]


@ways
@pytest.mark.parametrize("offers", ["another name", "another authority", "no TLS"])
# The setting is what counts: an address that asks for less is held to it.
@pytest.mark.parametrize("options", ["", "?ssl=disable", "?ssl=prefer"])
async def test_any_other_server_is_refused_before_the_login(
    connect: Connect,
    offers: str,
    options: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ours, theirs = Authority.make("ours"), Authority.make("theirs")
    _asks(monkeypatch, tls=True, ca=ours.file(tmp_path / "ca.pem"))
    served = {
        "another name": ours.signs("db.example.com", tmp_path / "name.pem"),
        "another authority": theirs.signs("localhost", tmp_path / "theirs.pem"),
        "no TLS": None,
    }[offers]

    async with postgres(served) as heard:
        with pytest.raises(OSError, match="certificate verify failed|rejected SSL"):
            await connect(_at(heard.port, options))

    assert heard.logins == []


@ways
async def test_without_a_file_the_machines_own_authorities_verify(
    connect: Connect, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _asks(monkeypatch, tls=True)

    served = Authority.make("ours").signs("localhost", tmp_path / "server.pem")
    async with postgres(served) as heard:
        with pytest.raises(ssl.SSLCertVerificationError):
            await connect(_at(heard.port))

    assert heard.logins == []


@ways
@pytest.mark.parametrize(
    ("options", "offers_tls", "logins"),
    [
        ("", True, [True]),
        ("", False, [False]),
        ("?ssl=require", True, [True]),
        ("?ssl=require", False, []),
        ("?ssl=disable", True, [False]),
        ("?ssl=require&prepared_statement_cache_size=0", True, [True]),
    ],
)
async def test_without_the_setting_an_address_does_what_it_did(
    connect: Connect,
    options: str,
    offers_tls: bool,
    logins: list[bool],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _asks(monkeypatch, tls=False)
    offered = Authority.make("any").signs("elsewhere", tmp_path / "server.pem")

    async with postgres(offered if offers_tls else None) as heard:
        with pytest.raises(Exception, match="the login came this far|rejected SSL"):
            await connect(_at(heard.port, options))

    assert heard.logins == logins


async def test_the_servers_own_connections_are_held_to_it() -> None:
    """The engine is built as the module is read, so in a process of its own."""
    code = (
        "import asyncio\n"
        "from app.db.database import engine\n"
        "async def main():\n"
        "    async with engine.connect(): pass\n"
        "asyncio.run(main())\n"
    )
    async with postgres(None) as heard:
        env = os.environ | {"DATABASE__URL": _at(heard.port), "DATABASE__TLS": "true"}
        ran = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    assert "rejected SSL upgrade" in ran.stderr
    assert heard.logins == []


def test_a_file_that_verifies_nothing_is_refused_by_name(tmp_path: Path) -> None:
    good = Authority.make("ours").file(tmp_path / "ca.pem")
    empty = tmp_path / "empty.pem"
    empty.write_text("no certificate")

    assert DatabaseSettings(tls=True, tls_ca_file=good).tls_context is not None
    for given in (
        {"tls": True, "tls_ca_file": str(tmp_path / "missing.pem")},
        {"tls": True, "tls_ca_file": str(empty)},
        # Somebody who names the file believes that it is used.
        {"tls_ca_file": good},
    ):
        with pytest.raises(ValidationError, match="DATABASE__TLS_CA_FILE"):
            DatabaseSettings(**given)


@pytest.mark.parametrize(
    ("place", "missing"),
    [
        ("@timescaledb:5432/luxswirl", None),
        ("@localhost/luxswirl", None),
        ("@127.0.0.1/luxswirl", None),
        ("@[::1]:5432/luxswirl", None),
        ("/luxswirl?host=/var/run/postgresql", None),
        ("@db.example.com/luxswirl?ssl=verify-full", None),
        ("@db.example.com/luxswirl", "Nothing requires it"),
        ("@10.0.0.5/luxswirl?ssl=prefer", "Nothing requires it"),
        ("@db.example.com/luxswirl?ssl=require", "nothing verifies"),
        ("/luxswirl?host=localhost:5432&host=db.example.com:5432", "Nothing requires"),
    ],
)
def test_a_database_elsewhere_is_told_of_where_nothing_verifies_it(
    place: str, missing: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PGSSLMODE", raising=False)
    user = "u:pw" if place.startswith("@") else ""

    said = what_is_missing(f"postgresql+asyncpg://{user}{place}")

    if missing is None:
        assert said is None
    else:
        assert said is not None
        assert missing in said
