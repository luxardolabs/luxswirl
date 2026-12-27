"""What a mask leaves of a result, TLS end to end, and the checks cache."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import ipaddress
import json
import logging
import ssl
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_manager import CheckManager
from app.agent.check_slots import CheckSlots
from app.agent.credentials import AgentCredentials
from app.checks import _ssrf_policy
from app.checks._secret_login import _verifying
from app.checks._secrets import GivenSecrets
from app.checks.mysql import MySQLCheck
from app.checks.postgres import PostgreSQLCheck
from app.shared.check_error import CheckErrorType, CheckFailureKind
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


@pytest.fixture(autouse=True)
def _own_trust() -> Iterator[None]:
    """The context a login is verified with is kept for the process: none of another
    test's authorities is trusted here, nor one of these afterwards."""
    _verifying.cache_clear()
    yield
    _verifying.cache_clear()


@pytest.fixture(autouse=True)
def _default_policy() -> None:
    _ssrf_policy.apply_server_policy({"block_private_networks": False})


def _executor(queue: asyncio.Queue[dict[str, Any]]) -> CheckExecutor:
    return CheckExecutor(
        config={"agent_id": "a"},
        metrics=dict.fromkeys(
            (
                "checks_executed",
                "checks_succeeded",
                "checks_failed",
                "result_queue_max_size",
            ),
            0,
        ),
        check_stats={
            "db": {"successes": 0, "failures": 0, "total_runs": 0, "total_latency": 0}
        },
        semaphore=CheckSlots(1),
        result_queue=queue,
        last_state={},
        run_id="r",
    )


def _config(
    kind: str, url: str, origin: str, value: str, **more: Any
) -> dict[str, Any]:
    return {
        "check_id": str(uuid4()),
        "name": "db",
        "check_type": kind,
        "target": "db",
        "connection_string": url,
        "timeout": 3,
        "secrets": GivenSecrets(
            [{"name": "db", "value": value, "origins": [origin], **more}]
        ),
    }


@pytest.mark.parametrize(
    "value",
    [
        "correct horse battery staple",
        "correct connection battery staple",
        "connection",
    ],
    ids=["control", "passphrase", "one-word"],
)
@pytest.mark.parametrize("kind", ["postgres", "mysql"])
async def test_a_down_databases_result_keeps_a_category_the_server_takes(
    kind: str, value: str
) -> None:
    scheme = "postgresql" if kind == "postgres" else "mysql"
    options = "sslmode=disable" if kind == "postgres" else "ssl=false"
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    made = PostgreSQLCheck if kind == "postgres" else MySQLCheck
    await _executor(queue).run_check(
        made(
            _config(
                kind,
                f"{scheme}://u:{{{{secret:db}}}}@127.0.0.1:1/app?{options}",
                f"{scheme}://127.0.0.1:1",
                value,
                allow_unverified_tls=True,
            )
        )
    )
    result = queue.get_nowait()
    assert result["success"] is False
    assert result["error_type"] in set(CheckErrorType), result
    assert result["error_kind"] in set(CheckFailureKind), result


# ── TLS end to end, with a CA of our own ──────────────────────────────────────


def _ca_and_server(tmp: Path, san: str) -> tuple[Path, ssl.SSLContext]:
    now = datetime.datetime.now(datetime.UTC)

    def build(name: str, key: Any, issuer: str, signer: Any, ca: bool) -> Any:
        b = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()),
                False,
            )
        )
        if ca:
            b = b.add_extension(
                x509.KeyUsage(
                    True, False, False, False, False, True, True, False, False
                ),
                True,
            )
        else:
            b = b.add_extension(
                x509.SubjectAlternativeName(
                    [x509.IPAddress(ipaddress.ip_address(san))]
                ),
                False,
            )
        return b.sign(signer, hashes.SHA256())

    ca_key = ec.generate_private_key(ec.SECP256R1())
    key = ec.generate_private_key(ec.SECP256R1())
    ca = build("test ca", ca_key, "test ca", ca_key, True)
    leaf = build("db", key, "test ca", ca_key, False)
    ca_file, chain = tmp / "ca.pem", tmp / "leaf.pem"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    chain.write_bytes(
        leaf.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(chain)
    return ca_file, ctx


@pytest.mark.parametrize(
    ("trusted", "san", "sent"),
    [
        (True, "127.0.0.1", True),
        (False, "127.0.0.1", False),
        (True, "127.0.0.9", False),
    ],
    ids=["control-verified", "unknown-ca", "wrong-name"],
)
async def test_the_password_is_sent_only_to_a_server_that_proves_itself(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    trusted: bool,
    san: str,
    sent: bool,
) -> None:
    ca, ctx = _ca_and_server(tmp_path, san)
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    # What an operator's shell can hold: none of it may weaken the login.
    monkeypatch.setenv("PGSSLMODE", "disable")
    monkeypatch.setenv("PGPASSWORD", "from-the-environment")
    monkeypatch.setenv("PGHOST", "198.51.100.7")
    heard = bytearray()
    password = "pa55/w@rd:long"

    async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            (length,) = struct.unpack("!I", await r.readexactly(4))
            heard.extend(await r.readexactly(length - 4))
            w.write(b"S")
            await w.start_tls(ctx)
            (length,) = struct.unpack("!I", await r.readexactly(4))
            heard.extend(await r.readexactly(length - 4))
            w.write(b"R" + struct.pack("!II", 8, 3))
            await w.drain()
            heard.extend(await asyncio.wait_for(r.read(4096), 2))
            text = f"no login for {password} today"
            fields = b"SFATAL\0C28000\0M" + text.encode() + b"\0\0"
            w.write(b"E" + struct.pack("!I", len(fields) + 4) + fields)
            await w.drain()
        w.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    await _executor(queue).run_check(
        PostgreSQLCheck(
            _config(
                "postgres",
                f"postgresql://u:{{{{secret:db}}}}@127.0.0.1:{port}/app",
                f"postgresql://127.0.0.1:{port}",
                password,
            )
        )
    )
    server.close()
    result = queue.get_nowait()
    assert (password.encode() in heard) is sent, (bytes(heard), result)
    assert b"from-the-environment" not in heard
    assert password not in json.dumps(result), result


# ── The cache on disk, and an offline restart ─────────────────────────────────


@pytest.mark.parametrize("disabled", ["", "true"])
async def test_the_cache_holds_no_readable_value_and_an_offline_restart_uses_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    disabled: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    if disabled:
        monkeypatch.setenv("LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION", disabled)
    cache = tmp_path / "checks_cache.json"
    value = "cached-value-77"

    def manager() -> CheckManager:
        made = CheckManager(
            config={"agent_id": str(uuid4())},
            cache_file=cache,
            credentials=AgentCredentials(tmp_path / "agent_credentials.json"),
            on_orphaned_agent=None,
        )
        made.register_check_type("postgres", PostgreSQLCheck)
        return made

    origin = "postgresql://127.0.0.1:1"
    sent = [
        {
            "id": str(uuid4()),
            "display_name": "db",
            "check_type": "postgres",
            "target": origin,
            "connection_string": "postgresql://u:{{secret:db}}@127.0.0.1:1/app",
            "enabled": True,
            "secrets": [{"name": "db", "value": value, "origins": [origin]}],
        }
    ]
    first = manager()

    async def fetch() -> list[dict[str, Any]]:
        return sent

    monkeypatch.setattr(first, "fetch_checks_from_server", fetch)
    await first.load_checks()
    assert cache.exists()
    assert value.encode() not in cache.read_bytes()

    second = manager()

    async def down() -> list[dict[str, Any]]:
        raise ConnectionError("down")

    monkeypatch.setattr(second, "fetch_checks_from_server", down)
    (check,) = await second.load_checks()
    result = await check.run()
    assert result["error"].startswith("Cannot connect"), result
    assert value not in caplog.text
    assert value not in repr(check.config)
