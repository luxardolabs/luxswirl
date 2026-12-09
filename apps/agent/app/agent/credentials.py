"""
Agent credentials manager.

Handles saving/loading the agent UUID, its API key and its recovery secret to
persistent storage.

Credentials are encrypted using Fernet (AES-128-CBC + HMAC) under the install's
own random key (`install_key.py`), kept owner-only beside them in the data
directory. A file still encrypted under the key the agent once derived from the
hostname and machine-id is read with that key once and written again under the
install's key.
"""

import errno
import json
import os
import tempfile
from pathlib import Path
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken

from app.agent.install_key import (
    EncryptionKeyError,
    install_key,
    key_file,
    legacy_key,
    read_install_key,
    sync_directory,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.credentials")

# Why a rename cannot replace the credentials file: it is a mount of its own
# (EBUSY, EXDEV), or its directory takes no new file (EACCES, EPERM).
_NO_RENAME_ERRNOS = frozenset({errno.EBUSY, errno.EXDEV, errno.EACCES, errno.EPERM})


def _write_in_place(target: Path, content: bytes, reason: OSError) -> None:
    """Rewrite `target` in place, where no rename can replace it.

    Opened without truncating, written, then cut to length and flushed: a
    write that fails part way can still leave the file damaged, which is why
    this is only the fallback.
    """
    logger.warning(
        "Credentials file cannot be replaced atomically: rewriting it in place",
        extra={"credentials_file": str(target), "reason": reason.strerror},
    )
    fd = os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)
        handle.truncate()
        handle.flush()
        os.fsync(handle.fileno())


class AgentCredentials:
    """
    Manages agent credentials (UUID and API key).

    Credentials are encrypted at rest using Fernet encryption under the
    install's own key, kept in the same directory. Plaintext files, and files
    encrypted under the old derived key, are read and written again under it.
    """

    # Salt of the key derived from hostname + machine-id, before installs had a
    # key of their own: kept only to read a file written under it.
    LEGACY_ENCRYPTION_SALT = b"luxswirl-agent-credentials-v1"

    def __init__(self, credentials_file: str = "/app/data/agent_credentials.json"):
        """
        Initialize credentials manager.

        Args:
            credentials_file: Path to credentials file (must be in mounted volume)
        """
        self.credentials_file = Path(credentials_file)
        self._key: bytes | None = None
        self.agent_id: UUID | None = None
        self.api_key: str | None = None
        # Issued once at registration; recover-key needs it with the
        # registration key. None for credentials saved before it existed.
        self.recovery_secret: str | None = None
        # True while api_key is a recovered key the file does not hold yet
        # (its save failed): retry_unsaved() writes it once it can.
        self.unsaved = False
        self._encryption_enabled = True  # Can be disabled via env var for debugging

        # Check if encryption should be disabled (for testing/migration)
        if os.getenv("LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION") == "true":
            logger.warning(
                "⚠️  Credential encryption DISABLED via LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION"
            )
            self._encryption_enabled = False

    @property
    def data_dir(self) -> Path:
        """The agent's data directory, which holds the install's key: the
        directory the credentials file is really in (a symlink followed), so
        the key sits on the same storage as what it encrypts."""
        return self.credentials_file.resolve().parent

    def encryption_key(self) -> bytes:
        """The install's key, generated and stored on first use; the checks
        cache is encrypted under it too.

        Raises:
            EncryptionKeyError: the key file is there but unusable.
        """
        if self._key is None:
            self._key = install_key(self.data_dir)
        return self._key

    def _decrypt(self, content: bytes) -> tuple[dict[str, str], bool]:
        """The credentials in `content`, and whether they were under the old
        derived key (and so are to be written again under the install's).

        Raises:
            EncryptionKeyError: the key file is unusable, or neither key opens
                the file. A missing key is never generated here: a file it
                cannot open would be orphaned under a new one.
        """
        key = read_install_key(self.data_dir)
        if key is not None:
            self._key = key
            try:
                return json.loads(Fernet(key).decrypt(content).decode()), False
            except InvalidToken:
                logger.info(
                    "Credentials are not under the install's key: trying the legacy key",
                    extra={"credentials_file": str(self.credentials_file)},
                )
        try:
            decrypted = Fernet(legacy_key(self.LEGACY_ENCRYPTION_SALT)).decrypt(content)
        except InvalidToken as exc:
            if key is None:
                raise EncryptionKeyError(
                    f"No key file at {key_file(self.data_dir)}, and the credentials "
                    f"file {self.credentials_file} does not decrypt under the key "
                    "earlier releases derived from the hostname and machine-id. "
                    "Either: the agent was upgraded from such a release and its "
                    "hostname has changed since (start it with the hostname it "
                    "had); or the install's key file was lost (put it back from the "
                    "data volume's backup); or the file came from another install. "
                    "Otherwise delete the credentials file to register the agent "
                    "again."
                ) from exc
            raise EncryptionKeyError(
                f"The credentials file {self.credentials_file} cannot be decrypted "
                f"with the agent's encryption key file {key_file(self.data_dir)}. "
                "Restore that key file from the data volume's backup, or delete the "
                "credentials file to register the agent again."
            ) from exc
        return json.loads(decrypted.decode()), True

    def load(self) -> bool:
        """
        Load credentials from file (supports both encrypted and plaintext).

        Automatically detects file format and migrates plaintext, and files
        under the old derived key, to the install's key.

        Returns:
            True if credentials loaded successfully, False if file doesn't exist

        Raises:
            EncryptionKeyError: the install's key file is unusable, or the file
                cannot be decrypted with it: the agent stops rather than
                registering again over credentials it cannot read.
        """
        if not self.credentials_file.exists():
            if self._encryption_enabled:
                # Fail at start, not at the first save after registering: an
                # agent that can keep no key would register again each restart.
                self.encryption_key()
            logger.info(
                "Credentials file not found",
                extra={"credentials_file": str(self.credentials_file)},
            )
            return False

        try:
            # Read file content (binary mode to support both formats)
            content = self.credentials_file.read_bytes()

            # Try to parse as JSON first (plaintext legacy format)
            try:
                data = json.loads(content.decode())
                logger.info("Loaded plaintext credentials (legacy format)")

                # Migrate to encrypted format
                if self._encryption_enabled:
                    logger.info("Migrating to encrypted format...")
                    agent_id = UUID(data["agent_id"])
                    api_key = data.get("api_key")
                    self.save(agent_id, api_key, data.get("recovery_secret"))
                    logger.info("✅ Migration complete - credentials now encrypted")

            except json.JSONDecodeError, UnicodeDecodeError:
                # Not JSON - must be encrypted format
                if not self._encryption_enabled:
                    logger.exception(
                        "Encrypted credentials found but encryption is disabled"
                    )
                    return False

                data, under_legacy_key = self._decrypt(content)
                logger.debug("Loaded encrypted credentials")
                if under_legacy_key:
                    logger.info("Re-encrypting credentials under the install's key")
                    self.save(
                        UUID(data["agent_id"]),
                        data.get("api_key"),
                        data.get("recovery_secret"),
                    )

            # Parse credentials
            self.agent_id = UUID(data["agent_id"])
            self.api_key = data.get("api_key")  # Optional - may not be set yet
            self.recovery_secret = data.get("recovery_secret")  # Optional (legacy)

            logger.info(
                "Loaded agent credentials",
                extra={"agent_id": str(self.agent_id)},
            )
            return True

        except EncryptionKeyError:
            raise
        # swallowed-exceptions: credential load/save degrades rather than aborting startup; the agent re-registers when it cannot read what it stored
        except Exception:
            logger.exception(
                "Failed to load credentials",
                extra={"credentials_file": str(self.credentials_file)},
            )
            if self._encryption_enabled:
                # The agent registers next: a key it cannot keep stops it now,
                # before the server makes an agent it could not save.
                self.encryption_key()
            return False

    def save(
        self,
        agent_id: UUID,
        api_key: str | None = None,
        recovery_secret: str | None = None,
    ) -> bool:
        """
        Save credentials to file (encrypted by default).

        A save for the agent already held keeps its recovery secret when none
        is passed: saving the key after approval must not drop it.

        Args:
            agent_id: Agent UUID from registration
            api_key: Optional API key from approval
            recovery_secret: The recovery secret registration returned

        Returns:
            True if saved successfully

        Raises:
            EncryptionKeyError: the install's key cannot be read or made.
        """
        try:
            # Ensure directory exists
            self.credentials_file.parent.mkdir(parents=True, exist_ok=True)

            # Prepare credentials data
            data = {
                "agent_id": str(agent_id),
            }

            if api_key:
                data["api_key"] = api_key

            if recovery_secret is None and str(agent_id) == str(self.agent_id):
                recovery_secret = self.recovery_secret
            if recovery_secret:
                data["recovery_secret"] = recovery_secret

            if self._encryption_enabled:
                # Encrypt credentials with Fernet
                fernet = Fernet(self.encryption_key())
                plaintext = json.dumps(data).encode()
                encrypted = fernet.encrypt(plaintext)

                # Write encrypted binary data
                self._write_atomically(encrypted)
                logger.debug("Saved encrypted credentials")
            else:
                # Write plaintext JSON (for debugging/testing only)
                self._write_atomically(json.dumps(data, indent=2).encode())
                logger.warning("Saved plaintext credentials (encryption disabled)")

            # Set restrictive file permissions (owner read/write only)
            try:
                self.credentials_file.chmod(0o600)
            # swallowed-exceptions: credential load/save degrades rather than aborting startup; the agent re-registers when it cannot read what it stored
            except Exception:
                logger.warning(
                    "Failed to set 0600 permissions on credentials file",
                    exc_info=True,
                )

            # Update in-memory state
            self.agent_id = agent_id
            self.api_key = api_key
            self.recovery_secret = recovery_secret
            self.unsaved = False

            logger.info(
                "Saved agent credentials",
                extra={"agent_id": str(agent_id)},
            )
            return True

        except EncryptionKeyError:
            # The agent stops: what it saves now would be lost at restart.
            raise
        # swallowed-exceptions: credential load/save degrades rather than aborting startup; the agent re-registers when it cannot read what it stored
        except Exception:
            logger.exception(
                "Failed to save credentials",
                extra={"credentials_file": str(self.credentials_file)},
            )
            return False

    def _write_atomically(self, content: bytes) -> None:
        """Replace the credentials file with `content`, all or nothing.

        Written to a temporary file beside it (owner-only from the start),
        flushed to disk, then renamed over it: a save that fails part way (a
        full disk) leaves the old file whole, with the agent's id and recovery
        secret, instead of an empty one. A symlinked path is written through
        to its target. Where no rename can land (the file is a mount of its
        own, or its directory takes no new files) the file is rewritten in
        place, as it was before saves were atomic.
        """
        target = self.credentials_file.resolve()
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
            )
        except OSError as exc:
            if exc.errno not in _NO_RENAME_ERRNOS:
                raise
            _write_in_place(target, content, exc)
            return
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as tmp:
                tmp.write(content)
                tmp.flush()
                os.fsync(tmp.fileno())
            try:
                os.replace(tmp_path, target)
            except OSError as exc:
                if exc.errno not in _NO_RENAME_ERRNOS:
                    raise
                tmp_path.unlink(missing_ok=True)
                _write_in_place(target, content, exc)
                return
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        sync_directory(target.parent)

    def hold_unsaved(self, api_key: str) -> None:
        """Use `api_key` though it could not be saved, and save it later
        (`retry_unsaved`): the server has already replaced the old key."""
        self.api_key = api_key
        self.unsaved = True

    def hold_unsaved_registration(
        self, agent_id: UUID, recovery_secret: str | None
    ) -> None:
        """Use a new registration though it could not be saved, and save it
        later (`retry_unsaved`): the server has already created the agent, so
        registering again would create another."""
        self.agent_id = agent_id
        self.api_key = None
        self.recovery_secret = recovery_secret
        self.unsaved = True

    def retry_unsaved(self) -> None:
        """Save credentials `hold_unsaved` or `hold_unsaved_registration` kept
        in memory only, if there are any."""
        if not self.unsaved or self.agent_id is None:
            return
        if self.save(self.agent_id, self.api_key, self.recovery_secret):
            self.unsaved = False
            logger.info("Saved the agent credentials that could not be saved before")

    def has_credentials(self) -> bool:
        """Check if credentials are loaded."""
        return self.agent_id is not None

    def clear(self) -> bool:
        """
        Clear credentials from memory and delete credentials file.

        This is used when credentials are detected as invalid (orphaned agent)
        so the agent can re-register with the server.

        Returns:
            True if cleared successfully
        """
        try:
            # Clear in-memory credentials
            self.agent_id = None
            self.api_key = None
            self.recovery_secret = None
            self.unsaved = False

            # Delete credentials file if it exists
            if self.credentials_file.exists():
                self.credentials_file.unlink()
                logger.info(
                    "Deleted credentials file",
                    extra={"credentials_file": str(self.credentials_file)},
                )
            else:
                logger.debug("No credentials file to delete")

            return True

        # swallowed-exceptions: credential load/save degrades rather than aborting startup; the agent re-registers when it cannot read what it stored
        except Exception:
            logger.exception("Failed to clear credentials")
            return False
