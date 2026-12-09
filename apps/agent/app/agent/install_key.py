"""The install's own encryption key, shared by the credentials file and the
checks cache.

A Fernet key generated once per install (`Fernet.generate_key`, from the OS's
random source) and kept in the agent's data directory as `agent_encryption.key`,
owner-only (0600). It is written once and never replaced: a key file that is
there but cannot be read, or does not hold a Fernet key, raises
`EncryptionKeyError` naming it, since a new key would orphan every file
encrypted under the old one.

A key in place is read without a lock: it only ever appears whole, by rename.
Only a process that finds no key takes the makers' lock,
`.agent_encryption.key.lock` in the data directory, on every filesystem. Under
it, it reads again and, if there is still no key, writes a new one to a
temporary file, flushes it and renames it into place, so a key another process
made is never replaced, a process killed part way leaves only its temporary
file (never a partial key), and the temporary files of killed processes are
removed under the lock by the next one that makes the key.

`legacy_key` is the key the agent derived before it had one of its own (from the
hostname and machine-id, which every default install shares). It is kept only to
read a file still encrypted under it, once, before that file is written again
under the install's key.
"""

import base64
import fcntl
import hashlib
import os
import socket
import stat
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

from app.shared.logger import get_logger

logger = get_logger("luxswirl.install_key")

KEY_FILE_NAME = "agent_encryption.key"

# The lock every process holds while it reads or makes the key, and the
# temporary files a process killed while making it leaves behind.
_LOCK_NAME = f".{KEY_FILE_NAME}.lock"
_TEMP_PREFIX = f".{KEY_FILE_NAME}."
_TEMP_SUFFIX = ".tmp"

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

    Safe without the lock: a key file only ever appears whole, by rename.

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
    _keep_owner_only(path)
    return key


def _keep_owner_only(path: Path) -> None:
    """Make a key file others can read owner-only again (a restore by `cp -r`
    without -p leaves it at the umask's 0644). One that cannot be changed is
    still used, with a warning: stopping the agent would protect nothing."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        logger.warning(
            "Could not read the encryption key file's permissions",
            extra={"key_file": str(path), "reason": exc.strerror},
        )
        return
    if not mode & 0o077:
        return
    try:
        path.chmod(0o600)
    except OSError as exc:
        logger.warning(
            "The encryption key file is readable by others and could not be "
            "made owner-only",
            extra={
                "key_file": str(path),
                "mode": f"{mode:04o}",
                "reason": exc.strerror,
            },
        )
        return
    logger.warning(
        "The encryption key file was readable by others: made it owner-only (0600)",
        extra={"key_file": str(path), "mode": f"{mode:04o}"},
    )


def install_key(data_dir: Path) -> bytes:
    """The install's key: read when it is in place, else generated and stored
    holding the makers' lock.

    Raises:
        EncryptionKeyError: the key file is there but unusable; or the key
            cannot be made (the data directory takes no new file, the lock file
            cannot be opened, the write fails, or the filesystem has no file
            locks): nothing could be saved under a key that is not stored.
    """
    # No lock to read: a key file only ever appears whole, by rename, so one
    # that is there is complete. A key in place needs neither a writable lock
    # file nor a filesystem with locks.
    key = read_install_key(data_dir)
    if key is not None:
        return key
    target = key_file(data_dir)
    lock_fd = _hold_lock(data_dir, target)
    try:
        # Another process may have made it while this one waited.
        key = read_install_key(data_dir)
        if key is None:
            key = _place_new_key(data_dir, target)
            _remove_stale_temps(data_dir)
        return key
    finally:
        os.close(lock_fd)


def _hold_lock(data_dir: Path, target: Path) -> int:
    """Open and take the makers' lock (blocking while another holds it); the
    lock is released when the returned descriptor is closed."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _cannot_create(data_dir, target, exc) from exc
    lock = data_dir / _LOCK_NAME
    try:
        lock_fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise EncryptionKeyError(
            f"The agent's key lock file {lock} cannot be opened "
            f"({exc.strerror}{_owner_and_mode(lock)}). The agent takes it to make its "
            f"encryption key file {target}: make the lock file the agent's own, or "
            "remove it (an earlier run as another user may have left it)."
        ) from exc
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
    except OSError as exc:
        os.close(lock_fd)
        raise EncryptionKeyError(
            f"The agent's data directory {data_dir} does not support file locks "
            f"({exc.strerror}). The agent takes one to make and read its encryption "
            f"key file {target} safely: put the data directory on a filesystem "
            "that supports flock, such as a local Docker volume."
        ) from exc
    return lock_fd


def _owner_and_mode(path: Path) -> str:
    """ ", owner uid N, mode 0NNN" for an existing file, else nothing."""
    try:
        info = path.stat()
    except OSError:
        return ""
    return f", owner uid {info.st_uid}, mode {stat.S_IMODE(info.st_mode):04o}"


def _place_new_key(data_dir: Path, target: Path) -> bytes:
    """Generate a key, write it to a temporary file (0600 from the start),
    flush it, rename it onto `target` and flush the directory. Called under
    the lock with no key in place."""
    key = Fernet.generate_key()
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=data_dir, prefix=_TEMP_PREFIX, suffix=_TEMP_SUFFIX
        )
    except OSError as exc:
        raise _cannot_create(data_dir, target, exc) from exc
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(key)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.rename(tmp_path, target)
    except OSError as exc:
        tmp_path.unlink(missing_ok=True)
        raise _cannot_create(data_dir, target, exc) from exc
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    sync_directory(data_dir)
    logger.info("Generated the agent's encryption key", extra={"key_file": str(target)})
    return key


def _cannot_create(data_dir: Path, target: Path, exc: OSError) -> EncryptionKeyError:
    return EncryptionKeyError(
        f"The agent's encryption key file {target} cannot be created "
        f"({exc.strerror}). The agent's data directory {data_dir} must be "
        "writable by the agent: its credentials are encrypted under a key "
        "kept there."
    )


def _remove_stale_temps(data_dir: Path) -> None:
    """Remove temporary key files left by processes killed while making the
    key. Run under the lock, once the key is placed: every maker holds the lock
    while it has a temporary file, so none found here is live."""
    for stale in data_dir.glob(f"{_TEMP_PREFIX}*{_TEMP_SUFFIX}"):
        try:
            stale.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "Could not remove a temporary key file a stopped agent left",
                extra={"path": str(stale), "reason": exc.strerror},
            )
            continue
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
