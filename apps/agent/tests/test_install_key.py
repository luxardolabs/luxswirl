"""The agent's files are encrypted under a random key of its own install.

The credentials file (data volume) and the checks cache (reports volume) are
both encrypted with a Fernet key generated once per install and kept, owner-only,
in the data directory beside the credentials (`agent_encryption.key`). Before
it, the key was derived from the hostname and machine-id, which every default
install shares (the image has no machine-id and compose fixes the hostname), so
anyone holding a copy of either file could read it. A file still encrypted under
that derived key is read once and written again under the install's own key.
A key file that is there but unusable stops the agent, naming the file: it is
never replaced, since that would orphan everything encrypted under it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import app as app_package
import httpx
import pytest
import pytest_asyncio
from app import main as agent_main
from app.agent import core as core_module
from app.agent import http_client
from app.agent import install_key as install_key_module
from app.agent.check_manager import CheckManager
from app.agent.credentials import AgentCredentials
from app.agent.registration import AgentRegistration
from app.shared import config as shared_config
from cryptography.fernet import Fernet, InvalidToken

pytestmark = pytest.mark.unit

KEY_FILE = "agent_encryption.key"
LOCK_FILE = f".{KEY_FILE}.lock"
TEMP_GLOB = f".{KEY_FILE}.*.tmp"
APP_ROOT = str(Path(app_package.__file__).resolve().parent.parent)
CREDENTIALS_SALT = b"luxswirl-agent-credentials-v1"
CACHE_SALT = b"luxswirl-checks-cache-v1"
REAL_MKSTEMP = tempfile.mkstemp
REAL_READ_BYTES = Path.read_bytes
SECRET = "luxswirl_rs_" + "ab" * 32
CHECKS = [{"name": "db", "type": "postgres", "target": "postgresql://u:pw@db/x"}]


@pytest.fixture(autouse=True)
def one_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every install in these tests has compose's fixed hostname."""
    monkeypatch.setattr(socket, "gethostname", lambda: "luxswirl_agent")
    monkeypatch.delenv("LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION", raising=False)


def _legacy_key(salt: bytes) -> bytes:
    """The key the agent derived before it had one of its own, spelled out here
    so the migration is held to the exact derivation old files were written with."""
    machine_id = ""
    for name in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        path = Path(name)
        if path.is_file():
            machine_id = path.read_text().strip()
            break
    if not machine_id:
        machine_id = salt.decode()
    material = f"{socket.gethostname()}:{machine_id}".encode()
    return base64.urlsafe_b64encode(
        hashlib.pbkdf2_hmac("sha256", material, salt, 100000)
    )


def _no_key_left(directory: Path) -> bool:
    """No key and no temporary key in `directory` (the makers' lock file may
    stay: it holds nothing)."""
    return not (directory / KEY_FILE).exists() and not list(directory.glob(TEMP_GLOB))


def _install(root: Path) -> tuple[AgentCredentials, CheckManager]:
    """One install: its data directory and its reports directory."""
    data = root / "data"
    reports = root / "reports"
    data.mkdir(parents=True)
    reports.mkdir(parents=True)
    credentials = AgentCredentials(str(data / "agent_credentials.json"))
    manager = CheckManager(
        config={"agent_id": "unknown"},
        cache_file=reports / "checks_cache.json",
        credentials=credentials,
        on_orphaned_agent=None,
    )
    return credentials, manager


def test_two_installs_with_one_hostname_cannot_read_each_others_files(
    tmp_path: Path,
) -> None:
    first_creds, first_cache = _install(tmp_path / "first")
    second_creds, second_cache = _install(tmp_path / "second")
    first_id = uuid4()
    assert first_creds.save(first_id, "luxswirl_ak_first")
    assert second_creds.save(uuid4(), "luxswirl_ak_second")
    first_cache.save_checks_cache(CHECKS, "v1")
    second_cache.save_checks_cache([], "v1")

    # The second install is handed a copy of the first one's files.
    shutil.copy(first_creds.credentials_file, second_creds.credentials_file)
    shutil.copy(first_cache.cache_file, second_cache.cache_file)

    stranger = AgentCredentials(str(second_creds.credentials_file))
    with pytest.raises(RuntimeError, match=KEY_FILE):
        stranger.load()
    assert stranger.agent_id is None
    assert second_cache.load_checks_cache() == ([], None)

    first_key = (first_creds.credentials_file.parent / KEY_FILE).read_bytes()
    second_key = (second_creds.credentials_file.parent / KEY_FILE).read_bytes()
    assert first_key != second_key
    with pytest.raises(InvalidToken):
        Fernet(second_key).decrypt(first_creds.credentials_file.read_bytes())


def test_files_under_the_derived_key_are_read_and_written_again_under_the_install_key(
    tmp_path: Path,
) -> None:
    credentials, manager = _install(tmp_path)
    agent_id = uuid4()
    credentials.credentials_file.write_bytes(
        Fernet(_legacy_key(CREDENTIALS_SALT)).encrypt(
            json.dumps(
                {"agent_id": str(agent_id), "api_key": "luxswirl_ak_old"}
            ).encode()
        )
    )
    manager.cache_file.write_bytes(
        Fernet(_legacy_key(CACHE_SALT)).encrypt(
            json.dumps({"checks": CHECKS, "config_version": "v7"}).encode()
        )
    )

    reloaded = AgentCredentials(str(credentials.credentials_file))
    assert reloaded.load()
    assert reloaded.agent_id == agent_id
    assert reloaded.api_key == "luxswirl_ak_old"
    assert manager.load_checks_cache() == (CHECKS, "v7")

    key_file = credentials.credentials_file.parent / KEY_FILE
    assert key_file.exists()
    install_key = Fernet(key_file.read_bytes())
    for path, salt in (
        (credentials.credentials_file, CREDENTIALS_SALT),
        (manager.cache_file, CACHE_SALT),
    ):
        with pytest.raises(InvalidToken):
            Fernet(_legacy_key(salt)).decrypt(path.read_bytes())
        install_key.decrypt(path.read_bytes())

    again = AgentCredentials(str(credentials.credentials_file))
    assert again.load()
    assert again.agent_id == agent_id


def test_the_key_file_is_owner_only(tmp_path: Path) -> None:
    credentials, _manager = _install(tmp_path)
    assert credentials.save(uuid4())

    key_file = credentials.credentials_file.parent / KEY_FILE
    assert key_file.exists()
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert not list(key_file.parent.glob(TEMP_GLOB))


def test_a_corrupt_key_file_stops_the_agent_and_is_never_replaced(
    tmp_path: Path,
) -> None:
    credentials, manager = _install(tmp_path)
    assert credentials.save(uuid4(), "luxswirl_ak_kept")
    manager.save_checks_cache(CHECKS, "v1")
    key_file = credentials.credentials_file.parent / KEY_FILE
    stored = credentials.credentials_file.read_bytes()
    cached = manager.cache_file.read_bytes()
    key_file.write_bytes(b"not a fernet key\n")

    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(credentials.credentials_file)).load()
    fresh = AgentCredentials(str(credentials.credentials_file))
    with pytest.raises(RuntimeError, match=KEY_FILE):
        fresh.save(uuid4(), "luxswirl_ak_other")
    CheckManager(
        config={"agent_id": "unknown"},
        cache_file=manager.cache_file,
        credentials=fresh,
        on_orphaned_agent=None,
    ).save_checks_cache([], "v2")

    assert key_file.read_bytes() == b"not a fernet key\n"
    assert credentials.credentials_file.read_bytes() == stored
    assert manager.cache_file.read_bytes() == cached


def test_an_unreadable_key_file_stops_the_agent(tmp_path: Path) -> None:
    credentials, _manager = _install(tmp_path)
    assert credentials.save(uuid4())
    key_file = credentials.credentials_file.parent / KEY_FILE
    key_file.unlink()
    key_file.mkdir()  # read fails with an OSError, as an unreadable file does

    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(credentials.credentials_file)).load()
    assert key_file.is_dir()


def test_a_lost_key_never_becomes_a_new_one_over_credentials_it_cannot_read(
    tmp_path: Path,
) -> None:
    credentials, _manager = _install(tmp_path)
    stored = Fernet(Fernet.generate_key()).encrypt(
        json.dumps({"agent_id": str(uuid4())}).encode()
    )
    credentials.credentials_file.write_bytes(stored)

    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(credentials.credentials_file)).load()
    assert not (credentials.credentials_file.parent / KEY_FILE).exists()
    assert credentials.credentials_file.read_bytes() == stored


def test_disabled_encryption_still_writes_plaintext_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION", "true")
    credentials, _manager = _install(tmp_path)
    agent_id = uuid4()
    assert credentials.save(agent_id, "luxswirl_ak_plain")

    stored = json.loads(credentials.credentials_file.read_text())
    assert stored["agent_id"] == str(agent_id)
    reloaded = AgentCredentials(str(credentials.credentials_file))
    assert reloaded.load()
    assert reloaded.api_key == "luxswirl_ak_plain"


async def test_the_agent_exits_naming_the_key_file_it_cannot_use(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "agent_credentials.json"
    assert AgentCredentials(str(path)).save(uuid4())
    (tmp_path / KEY_FILE).write_bytes(b"garbage")

    def agent(_config: dict[str, Any]) -> None:
        AgentCredentials(str(path)).load()

    monkeypatch.setattr(agent_main, "LuxSwirlAgent", agent)
    monkeypatch.setitem(
        shared_config.DEFAULT_AGENT_CONFIG, "server_url", "http://luxswirl_server:9000"
    )
    monkeypatch.setattr(sys, "argv", ["app.main"])
    with caplog.at_level(logging.ERROR):
        assert await agent_main.main() == 1
    assert any(
        r.exc_info is not None and str(tmp_path / KEY_FILE) in str(r.exc_info[1])
        for r in caplog.records
    )
    assert (tmp_path / KEY_FILE).read_bytes() == b"garbage"


def test_a_key_that_cannot_be_written_stops_the_agent_and_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(*_args: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full_disk)
    with pytest.raises(RuntimeError, match="No space"):
        install_key_module.install_key(tmp_path)
    assert _no_key_left(tmp_path)


def test_a_data_directory_that_refuses_the_key_stops_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read_only(*_args: Any) -> None:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(os, "rename", read_only)
    with pytest.raises(RuntimeError, match="Read-only"):
        install_key_module.install_key(tmp_path)
    assert _no_key_left(tmp_path)


def test_the_legacy_key_without_a_machine_id_is_hostname_and_salt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        install_key_module, "_MACHINE_ID_PATHS", (str(tmp_path / "machine-id"),)
    )
    expected = base64.urlsafe_b64encode(
        hashlib.pbkdf2_hmac(
            "sha256", b"luxswirl_agent:" + CACHE_SALT, CACHE_SALT, 100000
        )
    )
    assert install_key_module.legacy_key(CACHE_SALT) == expected


def _no_new_files_in(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """The directory takes no new file (a single-file mount on a read-only
    root, or a directory the agent's uid cannot write)."""

    def mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        if Path(kwargs.get("dir", "")).resolve() == directory.resolve():
            raise OSError(errno.EACCES, "Permission denied")
        return REAL_MKSTEMP(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)


def test_control_a_writable_data_directory_saves(tmp_path: Path) -> None:
    creds = AgentCredentials(str(tmp_path / "agent_credentials.json"))
    assert creds.save(uuid4(), recovery_secret="luxswirl_rs_x")


def test_a_data_directory_that_takes_no_new_file_stops_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No key can be made, so nothing can be saved: the agent stops at start
    rather than registering a new pending agent on every restart."""
    target = tmp_path / "agent_credentials.json"
    _no_new_files_in(monkeypatch, tmp_path)

    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(target)).load()
    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(target)).save(uuid4(), recovery_secret="luxswirl_rs_x")
    assert _no_key_left(tmp_path)


def test_a_legacy_file_in_a_directory_that_takes_no_new_file_stops_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file cannot leave the shared derived key, so the agent stops rather
    than run on with it."""
    target = tmp_path / "agent_credentials.json"
    stored = Fernet(_legacy_key(CREDENTIALS_SALT)).encrypt(
        json.dumps({"agent_id": str(uuid4()), "api_key": "ak"}).encode()
    )
    target.write_bytes(stored)
    _no_new_files_in(monkeypatch, tmp_path)

    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(target)).load()
    assert target.read_bytes() == stored


def test_a_corrupt_key_with_no_credentials_stops_the_agent(tmp_path: Path) -> None:
    key_file = tmp_path / KEY_FILE
    key_file.write_bytes(b"half-a-key")
    target = tmp_path / "agent_credentials.json"

    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(target)).load()
    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(target)).save(uuid4(), recovery_secret="luxswirl_rs_x")
    assert not target.exists()
    assert key_file.read_bytes() == b"half-a-key"


def test_a_corrupt_key_beside_plaintext_credentials_stops_the_agent(
    tmp_path: Path,
) -> None:
    target = tmp_path / "agent_credentials.json"
    target.write_text(json.dumps({"agent_id": str(uuid4()), "api_key": "ak"}))
    (tmp_path / KEY_FILE).write_bytes(b"half-a-key")

    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(target)).load()
    assert (tmp_path / KEY_FILE).read_bytes() == b"half-a-key"


def test_an_upgraded_install_whose_hostname_changed_is_told_so(
    tmp_path: Path,
) -> None:
    """No key file was ever made, so the error does not send the operator to
    restore one: it names the hostname the old key came from."""
    target = tmp_path / "agent_credentials.json"
    machine_id = CREDENTIALS_SALT.decode()
    for name in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        if Path(name).is_file():
            machine_id = Path(name).read_text().strip()
            break
    old_key = base64.urlsafe_b64encode(
        hashlib.pbkdf2_hmac(
            "sha256",
            f"old_host:{machine_id}".encode(),
            CREDENTIALS_SALT,
            100000,
        )
    )
    target.write_bytes(Fernet(old_key).encrypt(b'{"agent_id": "x"}'))

    with pytest.raises(RuntimeError, match="hostname") as refused:
        AgentCredentials(str(target)).load()
    assert str(refused.value).startswith(f"No key file at {tmp_path / KEY_FILE}")
    assert "Restore that key file" not in str(refused.value)
    assert not (tmp_path / KEY_FILE).exists()


# --- A credentials file load() cannot use, beside a key the agent cannot keep ---


class Server:
    """A fake server that registers every agent that asks."""

    def __init__(self) -> None:
        self.registered: list[UUID] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/agent/register":
            agent_id = uuid4()
            self.registered.append(agent_id)
            return httpx.Response(
                201,
                json={
                    "data": {
                        "agent_id": str(agent_id),
                        "status": "pending",
                        "message": "registered",
                        "recovery_secret": SECRET,
                    }
                },
            )
        return httpx.Response(404)


@pytest_asyncio.fixture
async def server() -> AsyncIterator[Server]:
    fake = Server()
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handle)
    )
    try:
        yield fake
    finally:
        await http_client.aclose_all()


def _unreadable(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """`target` exists but the agent's uid cannot read it."""

    def read_bytes(self: Path) -> bytes:
        if self == target:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return REAL_READ_BYTES(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def _registration(creds: AgentCredentials) -> AgentRegistration:
    config: dict[str, Any] = {
        "server_url": "https://server.example",
        "auth_key": "luxswirl_rk_shared",
    }
    registration = AgentRegistration(config, creds)
    registration.hostname = "agent-host"
    return registration


def _agent_main_with(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: Path
) -> None:
    """`main()` runs the real agent with its credentials at `target`."""
    monkeypatch.setattr(
        core_module, "AgentCredentials", lambda: AgentCredentials(str(target))
    )
    monkeypatch.setitem(
        shared_config.DEFAULT_AGENT_CONFIG, "server_url", "https://server.example"
    )
    monkeypatch.setitem(
        shared_config.DEFAULT_AGENT_CONFIG,
        "report_storage_path",
        str(tmp_path / "reports"),
    )
    monkeypatch.setattr(sys, "argv", ["app.main"])


async def test_control_unreadable_credentials_in_a_writable_dir_register_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    target = tmp_path / "agent_credentials.json"
    target.write_bytes(b"root-owned")
    _unreadable(monkeypatch, target)
    creds = AgentCredentials(str(target))

    assert creds.load() is False
    assert await _registration(creds).register_with_server() is True
    assert len(server.registered) == 1
    assert (tmp_path / KEY_FILE).exists()


async def test_unreadable_credentials_where_no_key_can_be_made_stop_before_registering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    target = tmp_path / "agent_credentials.json"
    target.write_bytes(b"root-owned")
    _unreadable(monkeypatch, target)
    _no_new_files_in(monkeypatch, tmp_path)
    creds = AgentCredentials(str(target))

    with pytest.raises(RuntimeError, match=KEY_FILE):
        creds.load()
    assert server.registered == []


async def test_a_corrupt_key_beside_credentials_with_no_agent_id_stops_the_agent(
    tmp_path: Path, server: Server
) -> None:
    target = tmp_path / "agent_credentials.json"
    target.write_text("{}")
    (tmp_path / KEY_FILE).write_bytes(b"half-a-key")

    with pytest.raises(RuntimeError, match=KEY_FILE):
        AgentCredentials(str(target)).load()
    assert server.registered == []
    assert (tmp_path / KEY_FILE).read_bytes() == b"half-a-key"


async def test_a_registration_whose_credentials_cannot_be_saved_stops_the_agent(
    tmp_path: Path, server: Server
) -> None:
    """A key that goes bad between the load and the save: registration lets
    the error through instead of reporting a failure the agent retries."""
    creds = AgentCredentials(str(tmp_path / "agent_credentials.json"))
    (tmp_path / KEY_FILE).write_bytes(b"half-a-key")

    with pytest.raises(RuntimeError, match=KEY_FILE):
        await _registration(creds).register_with_server()


async def test_an_agent_that_cannot_keep_its_key_exits_1_and_registers_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    """The whole agent, started three times as a restart policy would."""
    data = tmp_path / "data"
    data.mkdir()
    target = data / "agent_credentials.json"
    target.write_bytes(b"root-owned")
    _unreadable(monkeypatch, target)
    _no_new_files_in(monkeypatch, data)
    _agent_main_with(monkeypatch, tmp_path, target)

    results = [await agent_main.main() for _restart in range(3)]

    assert (results, len(server.registered)) == ([1, 1, 1], 0)


async def test_an_agent_whose_registration_fails_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run()` stops because it cannot continue: the exit code says so."""

    def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(unavailable)
    )
    _agent_main_with(
        monkeypatch, tmp_path, tmp_path / "data" / "agent_credentials.json"
    )
    try:
        assert await agent_main.main() == 1
    finally:
        await http_client.aclose_all()


# --- Making the key: one path on every filesystem, with real second processes ---

# Another agent process making the key, paused (or killed) with its temporary
# key written and flushed, just before it renames it into place.
_MAKER = """
import os, sys, time
from pathlib import Path
from app.agent import install_key as ik
real_rename = os.rename
def paused_rename(src, dst, *a, **k):
    sys.stdout.write("before-rename\\n"); sys.stdout.flush()
    time.sleep(float(sys.argv[2]))
    return real_rename(src, dst, *a, **k)
os.rename = paused_rename
try:
    key = ik.install_key(Path(sys.argv[1]))
except ik.EncryptionKeyError as exc:
    sys.stderr.write(f"EncryptionKeyError: {exc}\\n")
    sys.exit(3)
sys.stdout.write(key.decode() + "\\n")
"""


def _start_maker(data: Path, sleep: float) -> subprocess.Popen[str]:
    """Start a maker and return once its temporary key is written."""
    app_root = str(Path(app_package.__file__).resolve().parent.parent)
    proc = subprocess.Popen(
        [sys.executable, "-c", _MAKER, str(data), str(sleep)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(os.environ, PYTHONPATH=app_root),
        cwd=app_root,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "before-rename"
    return proc


def test_control_an_uninterrupted_maker_leaves_a_whole_key(tmp_path: Path) -> None:
    proc = _start_maker(tmp_path, 0.0)
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err
    assert out.strip().encode() == (tmp_path / KEY_FILE).read_bytes()
    assert sorted(p.name for p in tmp_path.iterdir()) == [LOCK_FILE, KEY_FILE]


def test_control_a_start_after_the_key_is_placed_uses_it(tmp_path: Path) -> None:
    key = install_key_module.install_key(tmp_path)
    assert install_key_module.install_key(tmp_path) == key


def test_the_key_is_placed_owner_only_beside_only_its_lock(tmp_path: Path) -> None:
    key = install_key_module.install_key(tmp_path)

    assert (tmp_path / KEY_FILE).read_bytes() == key
    assert (tmp_path / KEY_FILE).stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == [LOCK_FILE, KEY_FILE]


def test_concurrent_makers_share_one_key_and_none_is_stopped(tmp_path: Path) -> None:
    """A maker with its temporary key written holds the lock: another waits,
    then uses its key; no cleanup removes the first one's live temporary file."""
    proc = _start_maker(tmp_path, 2.0)
    key = install_key_module.install_key(tmp_path)  # waits on the lock
    out, err = proc.communicate(timeout=30)

    assert proc.returncode == 0, f"the first maker stopped: {err.strip()}"
    assert out.strip().encode() == key == (tmp_path / KEY_FILE).read_bytes()
    assert not list(tmp_path.glob(TEMP_GLOB))


def test_a_maker_killed_mid_create_leaves_no_partial_key_and_the_next_start_cleans_up(
    tmp_path: Path,
) -> None:
    proc = _start_maker(tmp_path, 30.0)
    proc.send_signal(signal.SIGKILL)
    proc.communicate(timeout=30)
    assert not (tmp_path / KEY_FILE).exists()
    leftover = list(tmp_path.glob(TEMP_GLOB))
    assert len(leftover) == 1

    assert AgentCredentials(str(tmp_path / "agent_credentials.json")).load() is False
    Fernet((tmp_path / KEY_FILE).read_bytes())
    assert not list(tmp_path.glob(TEMP_GLOB))


def test_a_stale_temp_is_removed_when_the_key_is_made(tmp_path: Path) -> None:
    """A temporary key can only be left with no key in place (a maker holds the
    lock while it has one, and makes one only when there is no key): the start
    that makes the key removes it."""
    stale = tmp_path / f".{KEY_FILE}.crashed.tmp"
    stale.write_bytes(Fernet.generate_key())

    key = install_key_module.install_key(tmp_path)
    assert (tmp_path / KEY_FILE).read_bytes() == key
    assert not stale.exists()


@pytest.mark.parametrize("refusal", [errno.ENOLCK, errno.EOPNOTSUPP])
def test_a_filesystem_without_locks_stops_the_agent_naming_the_data_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: int
) -> None:
    def no_locks(*_args: Any) -> None:
        raise OSError(refusal, os.strerror(refusal))

    monkeypatch.setattr(install_key_module.fcntl, "flock", no_locks)
    with pytest.raises(RuntimeError, match="lock") as refused:
        install_key_module.install_key(tmp_path)
    assert str(tmp_path) in str(refused.value)
    assert _no_key_left(tmp_path)


async def test_an_agent_on_a_filesystem_without_locks_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    server: Server,
) -> None:
    def no_locks(*_args: Any) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(install_key_module.fcntl, "flock", no_locks)
    data = tmp_path / "data"
    _agent_main_with(monkeypatch, tmp_path, data / "agent_credentials.json")

    with caplog.at_level(logging.ERROR):
        # Bounded: an agent that does not stop runs until it is killed.
        assert await asyncio.wait_for(agent_main.main(), 30) == 1
    assert server.registered == []
    assert any(
        r.exc_info is not None and str(data) in str(r.exc_info[1])
        for r in caplog.records
    )


def test_control_disabled_encryption_with_plaintext_in_a_read_only_dir_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With encryption disabled the key is never touched."""
    monkeypatch.setenv("LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION", "true")
    target = tmp_path / "agent_credentials.json"
    target.write_text(json.dumps({"agent_id": str(uuid4()), "api_key": "k"}))
    _no_new_files_in(monkeypatch, tmp_path)

    assert AgentCredentials(str(target)).load() is True
    assert not (tmp_path / KEY_FILE).exists()


def test_a_data_directory_where_the_lock_cannot_be_made_stops_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = os.open

    def no_new_lock(path: Any, *args: Any, **kwargs: Any) -> int:
        if Path(path).name == LOCK_FILE:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", no_new_lock)
    with pytest.raises(RuntimeError, match=KEY_FILE):
        install_key_module.install_key(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_stale_temp_that_cannot_be_removed_does_not_stop_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = tmp_path / f".{KEY_FILE}.crashed.tmp"
    stale.write_bytes(b"x")
    real_unlink = Path.unlink

    def refused(self: Path, missing_ok: bool = False) -> None:
        if self == stale:
            raise PermissionError(errno.EACCES, "Permission denied")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refused)
    key = install_key_module.install_key(tmp_path)
    assert (tmp_path / KEY_FILE).read_bytes() == key
    assert stale.exists()


# --- A key in place is read without the lock; the lock is only for making one ---


def _no_flock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The data directory is on a filesystem without locks (NFS without lockd)."""

    def no_locks(*_args: Any) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(install_key_module.fcntl, "flock", no_locks)


def _existing_install(data: Path) -> tuple[bytes, Path]:
    """An install that already made its key and saved credentials under it."""
    data.mkdir(parents=True, exist_ok=True)
    target = data / "agent_credentials.json"
    assert AgentCredentials(str(target)).save(uuid4(), "ak", SECRET)
    return (data / KEY_FILE).read_bytes(), target


def test_control_credentials_under_a_kept_key_load_without_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key, target = _existing_install(tmp_path)
    _no_flock(monkeypatch)
    assert AgentCredentials(str(target)).load() is True


def test_a_kept_key_is_read_on_a_filesystem_without_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _target = _existing_install(tmp_path)
    _no_flock(monkeypatch)
    assert install_key_module.install_key(tmp_path) == key


def test_a_kept_key_with_deleted_credentials_is_used_without_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting the credentials file is what the key errors tell the operator
    to do: with the key kept, nothing needs making, so nothing needs the lock."""
    key, target = _existing_install(tmp_path)
    target.unlink()
    _no_flock(monkeypatch)
    creds = AgentCredentials(str(target))
    assert creds.load() is False
    assert creds.encryption_key() == key


async def test_an_agent_with_a_kept_key_registers_on_a_filesystem_without_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    key, target = _existing_install(data)
    target.unlink()
    _no_flock(monkeypatch)
    _agent_main_with(monkeypatch, tmp_path, target)
    fake = Server()

    def registers_then_busy(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/agent/register":
            return fake.handle(request)
        return httpx.Response(503)  # transient: the agent keeps what it saved

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(registers_then_busy)
    )
    try:
        task = asyncio.create_task(agent_main.main())
        for _ in range(200):
            if target.exists() or task.done():
                break
            await asyncio.sleep(0.05)
        exited = task.result() if task.done() else None
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    finally:
        await http_client.aclose_all()
    assert exited != 1, "the agent stopped though its key was in place"
    assert len(fake.registered) == 1
    stored = json.loads(Fernet(key).decrypt(target.read_bytes()))
    assert UUID(stored["agent_id"]) == fake.registered[0]


# --- A lock file the agent's uid cannot open (left by an earlier root run) ---


def _run_as_agent_uid(code: str, data: Path) -> subprocess.CompletedProcess[str]:
    """Run `code` as the image's non-root user (uid 1000) when tests run as root."""
    preexec = None
    if os.geteuid() == 0:

        def preexec() -> None:
            os.setgid(1000)
            os.setuid(1000)

    return subprocess.run(
        [sys.executable, "-c", code, str(data)],
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONPATH=APP_ROOT),
        cwd=APP_ROOT,
        preexec_fn=preexec,
        timeout=60,
    )


_READ_KEY = """
import sys
from pathlib import Path
from app.agent import install_key as ik
try:
    print(ik.install_key(Path(sys.argv[1])).decode())
except ik.EncryptionKeyError as exc:
    print(f"EncryptionKeyError: {exc}", file=sys.stderr)
    sys.exit(3)
"""


def _agent_data_with_root_owned_lock(with_key: bool) -> tuple[Path, bytes | None]:
    """A data directory the agent (uid 1000) owns, with a lock file an earlier
    root run left at 0600, and the agent's own key when `with_key`."""
    # pytest's base temp is root-only (0700): put the volume where uid 1000
    # can reach it, as /app/data is.
    data = Path(tempfile.mkdtemp(prefix="luxswirl-524-", dir="/tmp")) / "data"
    data.mkdir()
    os.chmod(data.parent, 0o755)
    key = None
    if with_key:
        key = Fernet.generate_key()
        (data / KEY_FILE).write_bytes(key)
        os.chmod(data / KEY_FILE, 0o600)
    lock = data / LOCK_FILE
    lock.write_bytes(b"")
    if os.geteuid() == 0:
        os.chown(data, 1000, 1000)
        if with_key:
            os.chown(data / KEY_FILE, 1000, 1000)
        os.chmod(lock, 0o600)
    else:
        os.chmod(lock, 0o000)
    return data, key


def test_control_the_agent_uid_reads_its_key_when_the_lock_is_its_own() -> None:
    data, key = _agent_data_with_root_owned_lock(with_key=True)
    (data / LOCK_FILE).unlink()
    done = _run_as_agent_uid(_READ_KEY, data)
    assert done.returncode == 0, done.stderr
    assert key is not None
    assert done.stdout.strip().encode() == key


def test_a_root_owned_lock_file_does_not_stop_an_agent_whose_key_is_readable() -> None:
    data, key = _agent_data_with_root_owned_lock(with_key=True)
    done = _run_as_agent_uid(_READ_KEY, data)
    assert done.returncode == 0, f"stopped: {done.stderr.strip()}"
    assert key is not None
    assert done.stdout.strip().encode() == key


def test_a_lock_file_the_agent_cannot_open_is_named_with_its_owner_and_mode() -> None:
    """With no key yet the lock is needed: the error names the lock file and
    why it cannot be opened, not the data directory as unwritable."""
    data, _key = _agent_data_with_root_owned_lock(with_key=False)
    done = _run_as_agent_uid(_READ_KEY, data)
    assert done.returncode == 3
    assert str(data / LOCK_FILE) in done.stderr
    assert "Permission denied" in done.stderr
    if os.geteuid() == 0:
        assert "owner uid 0" in done.stderr
        assert "mode 0600" in done.stderr
    assert not (data / KEY_FILE).exists()


# --- Many first starts at once, and a maker killed while writing ---

_STARTER = """
import sys, time
from pathlib import Path
from app.agent.credentials import AgentCredentials
from app.agent.install_key import EncryptionKeyError
go = float(sys.argv[2])
while time.time() < go:
    pass
creds = AgentCredentials(str(Path(sys.argv[1]) / "agent_credentials.json"))
try:
    creds.load()
    print(creds.encryption_key().decode())
except EncryptionKeyError as exc:
    print(f"EncryptionKeyError: {exc}", file=sys.stderr)
    sys.exit(3)
"""


def test_eight_first_starts_at_once_make_one_key(tmp_path: Path) -> None:
    go = str(time.time() + 3.0)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _STARTER, str(tmp_path), go],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ, PYTHONPATH=APP_ROOT),
            cwd=APP_ROOT,
        )
        for _ in range(8)
    ]
    outs = [p.communicate(timeout=60) for p in procs]
    assert [p.returncode for p in procs] == [0] * 8, [e for _o, e in outs]
    keys = {o.strip() for o, _e in outs}
    assert keys == {(tmp_path / KEY_FILE).read_text().strip()}
    assert sorted(p.name for p in tmp_path.iterdir()) == [LOCK_FILE, KEY_FILE]
    assert stat.S_IMODE((tmp_path / KEY_FILE).stat().st_mode) == 0o600


_KILLED_WRITING = """
import os, sys, time
from pathlib import Path
from app.agent import install_key as ik
def stalled_fsync(fd):
    sys.stdout.write("writing\\n"); sys.stdout.flush()
    time.sleep(60)
os.fsync = stalled_fsync
ik.install_key(Path(sys.argv[1]))
"""


def test_a_maker_killed_while_writing_its_temp_blocks_no_one(tmp_path: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", _KILLED_WRITING, str(tmp_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(os.environ, PYTHONPATH=APP_ROOT),
        cwd=APP_ROOT,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "writing"
    assert len(list(tmp_path.glob(TEMP_GLOB))) == 1
    proc.kill()
    proc.communicate(timeout=30)
    assert not (tmp_path / KEY_FILE).exists()

    key = install_key_module.install_key(tmp_path)  # the lock died with it
    Fernet(key)
    assert sorted(p.name for p in tmp_path.iterdir()) == [LOCK_FILE, KEY_FILE]


# --- A key restored readable by others, and keys kept out of logs ---


def test_a_key_file_restored_world_readable_is_made_owner_only_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A restore by `cp -r` (no -p) writes the key at the umask's 0644."""
    _key, target = _existing_install(tmp_path)
    os.chmod(tmp_path / KEY_FILE, 0o644)

    with caplog.at_level(logging.WARNING):
        assert AgentCredentials(str(target)).load() is True
    assert stat.S_IMODE((tmp_path / KEY_FILE).stat().st_mode) == 0o600
    assert any("owner-only" in r.getMessage() for r in caplog.records)


def test_a_key_file_that_cannot_be_tightened_is_still_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _target = _existing_install(tmp_path)
    os.chmod(tmp_path / KEY_FILE, 0o644)

    def refused(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(Path, "chmod", refused)
    assert install_key_module.install_key(tmp_path) == key


def test_control_the_key_never_reaches_a_log_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("DEBUG"):
        key, target = _existing_install(tmp_path)
        AgentCredentials(str(target)).load()
        (tmp_path / KEY_FILE).write_bytes(b"half-a-key")
        with pytest.raises(RuntimeError):
            AgentCredentials(str(target)).load()
    text = caplog.text + json.dumps([vars(r) for r in caplog.records], default=str)
    assert key.decode() not in text
    assert "half-a-key" not in text
