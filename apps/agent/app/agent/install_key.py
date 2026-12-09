"""The install's own encryption key, shared by the credentials file and the
checks cache.

A Fernet key generated once per install (`Fernet.generate_key`, from the OS's
random source) and kept in the agent's data directory as `agent_encryption.key`,
owner-only (0600). It is written once and never replaced: a key file that is
there but cannot be read, or does not hold a Fernet key, raises
`EncryptionKeyError` naming it, since a new key would orphan every file
encrypted under the old one.

`legacy_key` is the key the agent derived before it had one of its own (from the
hostname and machine-id, which every default install shares). It is kept only to
read a file still encrypted under it, once, before that file is written again
under the install's key.
"""

import base64
import errno
import fcntl
import hashlib
import os
import socket
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

from app.shared.logger import get_logger

logger = get_logger("luxswirl.install_key")

KEY_FILE_NAME = "agent_encryption.key"

# Where a hard link cannot make the key file (a filesystem without them), it is
# renamed into place under a lock instead.
_NO_LINK_ERRNOS = frozenset(
    {
        errno.EPERM,
        errno.EOPNOTSUPP,
        errno.ENOTSUP,
        errno.EXDEV,
        errno.EMLINK,
        errno.ENOSYS,
    }
)
# The lock every process making the key without hard links holds, and the
# temporary files a killed one can leave behind.
_LOCK_NAME = f".{KEY_FILE_NAME}.lock"
_TEMP_GLOB = f".{KEY_FILE_NAME}.*.tmp"

_MACHINE_ID_PATHS = ("/etc/machine-id", "/var/lib/dbus/machine-id")


class EncryptionKeyError(RuntimeError):
    """The install's key file cannot be used, or a file cannot be read with it."""


def sync_directory(directory: Path) -> None:
    """Flush a rename in `directory` to disk, where the filesystem can.

    The file is already in place when this runs, so a filesystem that cannot
    flush a directory (EINVAL on some network and FUSE mounts) only loses the
    guarantee that the rename survives a power cut; the write still stands.
    """
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        logger.warning(
            "Could not flush the directory after writing",
            extra={"directory": str(directory), "reason": exc.strerror},
        )


def key_file(data_dir: Path) -> Path:
    """Where the install's key lives: the agent's data directory."""
    return data_dir / KEY_FILE_NAME


def read_install_key(data_dir: Path) -> bytes | None:
    """The install's key, or None when it has none yet.

    Raises:
        EncryptionKeyError: the key file is there but cannot be read or does
            not hold a Fernet key.
    """
    path = key_file(data_dir)
    try:
        key = path.read_bytes().strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise EncryptionKeyError(
            f"The agent's encryption key file {path} cannot be read ({exc.strerror}). "
            "Restore it from the data volume's backup; it is never replaced, since "
            "the agent's credentials and checks cache are encrypted under it."
        ) from exc
    try:
        Fernet(key)
    except ValueError as exc:
        raise EncryptionKeyError(
            f"The agent's encryption key file {path} does not hold a valid key. "
            "Restore it from the data volume's backup; it is never replaced, since "
            "the agent's credentials and checks cache are encrypted under it."
        ) from exc
    return key


def install_key(data_dir: Path) -> bytes:
    """The install's key, generated and stored on first use.

    Written to a temporary file (owner-only from the start), flushed, then
    linked into place; where the filesystem has no hard links, created
    exclusively in place. Either way a key another process made meanwhile is
    kept and used, never replaced.

    Raises:
        EncryptionKeyError: the key file is there but unusable, or it cannot be
            made (the data directory takes no new file, or the write fails):
            nothing could be saved under a key that is not stored.
    """
    existing = read_install_key(data_dir)
    if existing is not None:
        return existing
    target = key_file(data_dir)
    key = Fernet.generate_key()
    try:
        created = _create(data_dir, target, key)
    except OSError as exc:
        raise EncryptionKeyError(
            f"The agent's encryption key file {target} cannot be created "
            f"({exc.strerror}). The agent's data directory {data_dir} must be "
            "writable by the agent: its credentials are encrypted under a key "
            "kept there."
        ) from exc
    if not created:
        made = read_install_key(data_dir)
        if made is None:
            raise EncryptionKeyError(
                f"The agent's encryption key file {target} vanished while it was made."
            )
        return made
    sync_directory(data_dir)
    logger.info("Generated the agent's encryption key", extra={"key_file": str(target)})
    return key


def _create(data_dir: Path, target: Path, key: bytes) -> bool:
    """Store `key` at `target` unless a key is already there: True when it was
    stored, False when another process's key was there first."""
    data_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=data_dir, prefix=f".{KEY_FILE_NAME}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(key)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.link(tmp_path, target)
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno not in _NO_LINK_ERRNOS:
                raise
            return _rename_under_lock(data_dir, tmp_path, target)
        return True
    finally:
        tmp_path.unlink(missing_ok=True)


def _rename_under_lock(data_dir: Path, tmp_path: Path, target: Path) -> bool:
    """Where no hard link can place the key: rename the whole, flushed
    temporary file into place, holding the lock every maker takes and only if
    no key is there yet. True when it was placed, False when one was there.

    A rename is all or nothing, so a process killed here leaves at most its
    temporary file, never a partial key, and one that finds no key waits on
    the lock for the maker in progress. Temporary files left by killed makers
    are removed once a key is in place.
    """
    lock_fd = os.open(data_dir / _LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        placed = not target.exists()
        if placed:
            os.rename(tmp_path, target)
            sync_directory(data_dir)
        _remove_stale_temps(data_dir)
        return placed
    finally:
        os.close(lock_fd)


def _remove_stale_temps(data_dir: Path) -> None:
    """Remove the temporary files of makers that never placed their key. Run
    under the lock once a key is in place: any maker still holding one finds
    the key there and uses it."""
    for stale in data_dir.glob(_TEMP_GLOB):
        stale.unlink(missing_ok=True)
        logger.info(
            "Removed a temporary key file a stopped agent left",
            extra={"path": str(stale)},
        )


def legacy_key(salt: bytes) -> bytes:
    """The key derived from the hostname and machine-id, as the agent derived it
    before it had a key of its own. Only for reading a file written under it."""
    machine_id = ""
    for path_str in _MACHINE_ID_PATHS:
        try:
            machine_id = Path(path_str).read_text().strip()
            break
        except (FileNotFoundError, PermissionError) as exc:
            logger.info(
                "No machine-id read for the legacy key",
                extra={"path": path_str, "reason": exc.strerror},
            )
            continue
    if not machine_id:
        machine_id = salt.decode()
    key_material = f"{socket.gethostname()}:{machine_id}".encode()
    key_bytes = hashlib.pbkdf2_hmac("sha256", key_material, salt, 100000)
    return base64.urlsafe_b64encode(key_bytes)
