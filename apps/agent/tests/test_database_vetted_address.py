"""PostgreSQL and MySQL checks connect to an address their own lookup vetted, never to
what a driver's own lookup answers; TLS still checks the name, and several hosts, a host
from the environment and a unix socket are each reached as before."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import gc
import socket
import ssl
import struct
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.checks import _ssrf_policy
from app.checks.base import BaseCheck
from app.checks.mysql import MySQLCheck
from app.checks.postgres import PostgreSQLCheck
from app.shared.ssrf import SsrfBlockedError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from test_mysql_tls import BASE_CAPABILITIES, CLIENT_SSL, _handshake

pytestmark = pytest.mark.unit

METADATA = "169.254.169.254"
KINDS = {"postgresql": PostgreSQLCheck, "mysql": MySQLCheck}
LOGIN_REFUSED = "Authentication failed - invalid username or password"
Serve = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@pytest.fixture(autouse=True)
def _default_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Private networks allowed, and again after a test that has them blocked."""
    monkeypatch.setitem(_ssrf_policy._policy, "block_private_networks", False)


class Names:
    """The resolver: each name's answers in turn, the last one again and again, and the
    thread each was asked for on."""

    def __init__(self) -> None:
        self.answers: dict[str, list[list[str]]] = {}
        self.threads: list[str] = []
        self.real = socket.getaddrinfo

    def __call__(self, host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in self.answers:
            return self.real(host, port, *args, **kwargs)
        self.threads.append(threading.current_thread().name)
        turns = self.answers[host]
        found = turns.pop(0) if len(turns) > 1 else turns[0]
        if not found:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port or 0, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))
            for address in found
        ]


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> Names:
    made = Names()
    monkeypatch.setattr(socket, "getaddrinfo", made)
    return made


@pytest.fixture
def dialled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every address a socket was connected to."""
    seen: list[str] = []
    loop_type = asyncio.SelectorEventLoop
    real = loop_type.sock_connect

    async def spy(self: Any, sock: socket.socket, address: Any) -> None:
        seen.append(address if isinstance(address, str) else address[0])
        await real(self, sock, address)

    monkeypatch.setattr(loop_type, "sock_connect", spy)
    return seen


async def _refuse_postgres(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    """A PostgreSQL server that hears a login and refuses it, with no TLS."""
    with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
        while True:
            [length] = struct.unpack("!I", await r.readexactly(4))
            body = await r.readexactly(length - 4)
            if body[:4] == struct.pack("!I", 80877103):
                w.write(b"N")
                continue
            break
        said = b"SFATAL\0VFATAL\0C28P01\0Mno\0\0"
        w.write(b"E" + struct.pack("!I", len(said) + 4) + said)
        await w.drain()
    w.close()


def _mysql_error(sequence: int) -> bytes:
    body = b"\xff" + struct.pack("<H", 1045) + b"#28000no"
    return struct.pack("<I", len(body))[:3] + bytes([sequence]) + body


async def _refuse_mysql(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
        w.write(_handshake(BASE_CAPABILITIES))
        await w.drain()
        await r.read(4096)
        w.write(_mysql_error(2))
        await w.drain()
    w.close()


REFUSING: dict[str, Serve] = {"postgresql": _refuse_postgres, "mysql": _refuse_mysql}
Start = Callable[[Serve], Awaitable[int]]


@pytest_asyncio.fixture
async def start() -> AsyncIterator[Start]:
    servers: list[asyncio.Server] = []

    async def _start(serve: Serve) -> int:
        servers.append(await asyncio.start_server(serve, "127.0.0.1", 0))
        port: int = servers[-1].sockets[0].getsockname()[1]
        return port

    yield _start
    for server in servers:
        server.close()


def _check(url: str, **over: Any) -> BaseCheck:
    kind = url.partition(":")[0]
    return KINDS[kind](
        {
            "check_id": str(uuid4()),
            "name": "db",
            "check_type": "mysql" if kind == "mysql" else "postgres",
            "target": url,
            "timeout": 3,
            "retries": 1,
            **over,
        }
    )


@pytest.mark.parametrize("kind", KINDS)
async def test_a_name_that_answers_a_blocked_address_the_second_time_is_not_dialled(
    kind: str, names: Names, dialled: list[str]
) -> None:
    names.answers["db.test"] = [["192.0.2.10"], [METADATA]]
    with pytest.raises(SsrfBlockedError, match=METADATA):
        await _check(f"{kind}://u:p@db.test/d").run()
    assert dialled == []


@pytest.mark.parametrize("asks", ["", "?tls"])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_name_that_changes_after_its_first_connection_is_judged_again(
    kind: str, asks: str, names: Names, dialled: list[str], start: Start
) -> None:
    """A driver that connects once more, without TLS or to the next host, does it by a
    lookup of its own, held to the policy like the first."""
    port = await start(REFUSING[kind])
    names.answers["db.test"] = [["127.0.0.1"], ["127.0.0.1"], [METADATA]]
    tls = {"postgresql": "?sslmode=prefer", "mysql": "?ssl=true"}[kind] if asks else ""
    with contextlib.suppress(SsrfBlockedError):
        result = await _check(f"{kind}://u:p@db.test:{port}/d{tls}").run()
        assert result["success"] is False
    assert set(dialled) == {"127.0.0.1"}


@pytest.mark.parametrize("found", [["10.0.0.5"], ["::ffff:10.0.0.5"], ["127.0.0.1"]])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_name_that_turns_private_is_not_dialled_where_that_is_blocked(
    kind: str,
    found: list[str],
    names: Names,
    dialled: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(_ssrf_policy._policy, "block_private_networks", True)
    names.answers["db.test"] = [["192.0.2.10"], found]
    with pytest.raises(SsrfBlockedError):
        await _check(f"{kind}://u:p@db.test/d").run()
    assert dialled == []


@pytest.mark.parametrize("kind", KINDS)
async def test_each_run_goes_by_what_the_name_answers_then(
    kind: str, names: Names, dialled: list[str], start: Start
) -> None:
    port = await start(REFUSING[kind])
    check = _check(f"{kind}://u:p@db.test:{port}/d")
    names.answers["db.test"] = [["127.0.0.1"]]
    assert (await check.run())["error"] == LOGIN_REFUSED
    dialled.clear()
    names.answers["db.test"] = [[METADATA]]
    with pytest.raises(SsrfBlockedError, match=METADATA):
        await check.run()
    assert dialled == []


async def test_a_name_that_changes_before_a_query_is_cancelled_is_not_dialled(
    names: Names, dialled: list[str], start: Start
) -> None:
    """A query cut off is cancelled over a second connection, by the name again."""
    asked = asyncio.Event()

    async def hangs(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            [length] = struct.unpack("!I", await r.readexactly(4))
            await r.readexactly(length - 4)
            w.write(
                _message(b"R", struct.pack("!I", 0))
                + _message(b"S", b"server_version\x0017.0\0")
                + _message(b"K", struct.pack("!II", 1, 1))
                + _message(b"Z", b"I")
            )
            await w.drain()
            await r.readexactly(1)
            names.answers["db.test"] = [[METADATA]]
            asked.set()
            await r.read()
        w.close()

    port = await start(hangs)
    names.answers["db.test"] = [["127.0.0.1"]]
    check = _check(f"postgresql://u:p@db.test:{port}/d?sslmode=disable", timeout=1)
    run = asyncio.create_task(check.run())
    await asyncio.wait_for(asked.wait(), 5)
    await asyncio.wait([run], timeout=5)
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    await asyncio.sleep(0.2)
    assert set(dialled) == {"127.0.0.1"}


@pytest.mark.parametrize("kind", KINDS)
async def test_every_lookup_is_on_the_checks_own_threads(
    kind: str, names: Names, dialled: list[str], start: Start
) -> None:
    port = await start(REFUSING[kind])
    names.answers["db.test"] = [["127.0.0.1"]]
    result = await _check(f"{kind}://u:p@db.test:{port}/d").run()
    assert result["error"] == LOGIN_REFUSED
    assert set(dialled) == {"127.0.0.1"}
    assert names.threads
    assert not [t for t in names.threads if not t.startswith("target-lookup")]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_dead_address_leaves_the_next(
    kind: str, names: Names, dialled: list[str], start: Start
) -> None:
    port = await start(REFUSING[kind])
    names.answers["db.test"] = [["127.0.0.9", "127.0.0.1"]]
    result = await _check(f"{kind}://u:p@db.test:{port}/d").run()
    assert result["error"] == LOGIN_REFUSED
    assert dialled[:2] == ["127.0.0.9", "127.0.0.1"]


DROPS = "2001:db8::1"


@pytest.fixture
def dropped(monkeypatch: pytest.MonkeyPatch, dialled: list[str]) -> list[str]:
    """`dialled`, where nothing sent to `DROPS` is ever answered."""
    loop_type = asyncio.SelectorEventLoop
    real = loop_type.sock_connect

    async def drop(self: Any, sock: socket.socket, address: Any) -> None:
        if address[0] == DROPS:
            dialled.append(DROPS)
            await asyncio.sleep(60)
        await real(self, sock, address)

    monkeypatch.setattr(loop_type, "sock_connect", drop)
    return dialled


@pytest.mark.parametrize("kind", KINDS)
async def test_an_address_that_never_answers_leaves_time_for_the_next(
    kind: str, names: Names, dropped: list[str], start: Start
) -> None:
    """A host with an IPv6 route that drops everything is reached over IPv4."""
    port = await start(REFUSING[kind])
    names.answers["db.test"] = [[DROPS, "127.0.0.1"]]
    result = await _check(f"{kind}://u:p@db.test:{port}/d").run()
    assert result["error"] == LOGIN_REFUSED
    assert dropped[:2] == [DROPS, "127.0.0.1"]


def _message(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


def _postgres_that_is(standby: bool, asked: list[bool]) -> Serve:
    """A PostgreSQL server that lets anybody in and says whether it is a standby, and
    in `asked` that a query was sent to it, which it refuses."""

    async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            [length] = struct.unpack("!I", await r.readexactly(4))
            await r.readexactly(length - 4)
            state = b"on" if standby else b"off"
            w.write(
                _message(b"R", struct.pack("!I", 0))
                + _message(b"S", b"server_version\x0017.0\0")
                + _message(b"S", b"in_hot_standby\0" + state + b"\0")
                + _message(b"K", struct.pack("!II", 1, 1))
                + _message(b"Z", b"I")
            )
            await w.drain()
            while True:
                kind = await r.readexactly(1)
                [length] = struct.unpack("!I", await r.readexactly(4))
                await r.readexactly(length - 4)
                if kind == b"X":
                    break
                if kind in b"PQ":
                    asked.append(standby)
                    w.write(_message(b"E", b"SERROR\0VERROR\0C42501\0Mno\0\0"))
                if kind in b"SQ":
                    w.write(_message(b"Z", b"I"))
                await w.drain()
        w.close()

    return serve


@pytest.mark.parametrize("by", ["url", "environment"])
@pytest.mark.parametrize("wanted", ["primary", "standby", "read-write", "read-only"])
async def test_the_server_asked_for_is_found_among_several(
    wanted: str,
    by: str,
    names: Names,
    dialled: list[str],
    start: Start,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`target_session_attrs`, and the settings libpq reads of the environment."""
    asked: list[bool] = []
    ports = [
        await start(_postgres_that_is(standby, asked)) for standby in (True, False)
    ]
    names.answers["standby.test"] = names.answers["primary.test"] = [["127.0.0.1"]]
    if by == "url":
        url = (
            f"postgresql://u:p@standby.test:{ports[0]},primary.test:{ports[1]}/d"
            f"?sslmode=disable&target_session_attrs={wanted}"
        )
    else:
        url = "postgresql:///d"
        for name, value in {
            "PGHOST": "standby.test,primary.test",
            "PGPORT": f"{ports[0]},{ports[1]}",
            "PGUSER": "u",
            "PGPASSWORD": "p",
            "PGSSLMODE": "disable",
            "PGTARGETSESSIONATTRS": wanted,
        }.items():
            monkeypatch.setenv(name, value)
    result = await _check(url).run()
    assert result["success"] is False
    assert asked, result["error"]
    assert set(asked) == {wanted in ("standby", "read-only")}
    assert set(dialled) == {"127.0.0.1"}


@pytest.mark.parametrize("kind", KINDS)
async def test_a_policy_turned_on_between_two_addresses_holds_for_the_second(
    kind: str, names: Names, dialled: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    names.answers["db.test"] = [["192.0.2.10", "127.0.0.1"]]
    loop_type = asyncio.SelectorEventLoop
    heard = dialled

    async def dead(self: Any, sock: socket.socket, address: Any) -> None:
        heard.append(address[0])
        _ssrf_policy.apply_server_policy({"block_private_networks": True})
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr(loop_type, "sock_connect", dead)
    result = await _check(f"{kind}://u:p@db.test/d").run()
    assert result["success"] is False
    assert dialled == ["192.0.2.10"]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_name_with_no_address_is_a_failed_connection(
    kind: str, names: Names, dialled: list[str]
) -> None:
    names.answers["gone.test"] = [[]]
    result = await _check(f"{kind}://u:p@gone.test/d").run()
    assert result["error"].startswith("Cannot connect to gone.test:")
    assert result["error_type"] == "connection_error"
    assert dialled == []


async def test_each_host_of_a_list_is_tried_in_turn(
    names: Names, dialled: list[str], start: Start
) -> None:
    port = await start(_refuse_postgres)
    names.answers["one.test"] = [["127.0.0.9"]]
    names.answers["two.test"] = [["127.0.0.1"]]
    result = await _check(
        f"postgresql://u:p@one.test:{port},two.test:{port}/d?sslmode=disable"
    ).run()
    assert result["error"] == LOGIN_REFUSED
    assert dialled == ["127.0.0.9", "127.0.0.1"]


async def test_a_host_from_the_agents_environment_is_held_to_the_policy(
    names: Names, dialled: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PGHOST", METADATA)
    with pytest.raises(SsrfBlockedError, match=METADATA):
        await _check("postgresql:///d?user=u&password=p").run()
    assert METADATA not in dialled


async def test_a_unix_socket_is_reached(tmp_path: Path) -> None:
    server = await asyncio.start_unix_server(
        _refuse_postgres, tmp_path / ".s.PGSQL.5432"
    )
    async with server:
        result = await _check(f"postgresql://u:p@/d?host={tmp_path}").run()
    assert result["error"] == LOGIN_REFUSED


def _certificate(directory: Path, name: str) -> tuple[Path, ssl.SSLContext]:
    """A self-signed certificate for `name`, and a server's context that presents it."""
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
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(path)
    return path, context


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("certified", ["db.test", "other.test"])
async def test_tls_checks_the_name_and_never_the_address(
    kind: str,
    certified: str,
    names: Names,
    start: Start,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pem, context = _certificate(tmp_path, certified)
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    names.answers["db.test"] = [["127.0.0.1"]]
    offered: list[str | None] = []
    context.sni_callback = lambda _sock, name, _context: offered.append(name)

    async def postgres(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            await r.readexactly(8)
            w.write(b"S")
            await w.drain()
            await w.start_tls(context)
            await _refuse_postgres(r, w)

    async def mysql(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            w.write(_handshake(BASE_CAPABILITIES | CLIENT_SSL))
            await w.drain()
            await r.readexactly(36)
            await w.start_tls(context)
            await r.read(4096)
            w.write(_mysql_error(3))
            await w.drain()
            w.close()

    port = await start({"postgresql": postgres, "mysql": mysql}[kind])
    asks = {
        "postgresql": f"sslmode=verify-full&sslrootcert={pem}",
        "mysql": "ssl=true",
    }[kind]
    result = await _check(f"{kind}://u:p@db.test:{port}/d?{asks}").run()
    assert offered[:1] == ["db.test"]
    if certified == "db.test":
        assert result["error"] == LOGIN_REFUSED
    else:
        assert result["error"] != LOGIN_REFUSED
        assert "certificate" in result["error"].lower()


@pytest.mark.parametrize("kind", ["postgresql", "mysql", "mysql-tls"])
async def test_a_check_cut_off_closes_its_connection(kind: str) -> None:
    """The server takes the connection and says nothing; the check is cancelled."""
    taken, ended = asyncio.Event(), asyncio.Event()

    async def silent(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        taken.set()
        try:
            while await r.read(4096):
                pass
        except ConnectionError:
            pass
        ended.set()
        w.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    scheme, _, tls = kind.partition("-")
    url = f"{scheme}://u:p@127.0.0.1:{port}/d" + ("?ssl=true" if tls else "")
    gc.disable()
    try:
        run = asyncio.create_task(_check(url, timeout=20).run())
        await asyncio.wait_for(taken.wait(), 5)
        await asyncio.sleep(0.2)
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        del run
        await asyncio.wait_for(ended.wait(), 3)
    finally:
        gc.enable()
        server.close()
