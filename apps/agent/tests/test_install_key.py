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

import base64
import errno
import hashlib
import json
import logging
import os
import shutil
import socket
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app import main as agent_main
from app.agent import install_key as install_key_module
from app.agent.check_manager import CheckManager
from app.agent.credentials import AgentCredentials
from app.shared import config as shared_config
from cryptography.fernet import Fernet, InvalidToken

pytestmark = pytest.mark.unit

KEY_FILE = "agent_encryption.key"
CREDENTIALS_SALT = b"luxswirl-agent-credentials-v1"
CACHE_SALT = b"luxswirl-checks-cache-v1"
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
    assert not list(key_file.parent.glob(f".{KEY_FILE}*"))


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
    assert not fresh.save(uuid4(), "luxswirl_ak_other")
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


def test_a_key_another_process_made_first_is_kept_and_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    theirs = Fernet.generate_key()
    real_link = os.link

    def made_meanwhile(src: Any, dst: Any) -> None:
        Path(dst).write_bytes(theirs)
        real_link(src, dst)

    monkeypatch.setattr(os, "link", made_meanwhile)
    assert install_key_module.install_key(tmp_path) == theirs
    assert (tmp_path / KEY_FILE).read_bytes() == theirs
    assert [p.name for p in tmp_path.iterdir()] == [KEY_FILE]


def test_a_filesystem_without_hard_links_gets_the_key_by_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_links(*_args: Any) -> None:
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    key = install_key_module.install_key(tmp_path)

    assert (tmp_path / KEY_FILE).read_bytes() == key
    assert (tmp_path / KEY_FILE).stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == [KEY_FILE]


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


def test_a_failed_key_write_leaves_no_key_and_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(*_args: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full_disk)
    with pytest.raises(OSError, match="No space"):
        install_key_module.install_key(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_link_refused_otherwise_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read_only(*_args: Any) -> None:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(os, "link", read_only)
    with pytest.raises(OSError, match="Read-only"):
        install_key_module.install_key(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_key_that_vanishes_while_made_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def taken_then_gone(*_args: Any) -> None:
        raise FileExistsError(errno.EEXIST, "File exists")

    monkeypatch.setattr(os, "link", taken_then_gone)
    with pytest.raises(RuntimeError, match=KEY_FILE):
        install_key_module.install_key(tmp_path)
    assert list(tmp_path.iterdir()) == []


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
