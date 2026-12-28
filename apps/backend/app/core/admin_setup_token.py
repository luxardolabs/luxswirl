# luxarch:admin-bootstrap-token asset v1 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit admin-bootstrap-token`.
"""The file that holds the one-time `/setup` token. `luxarch --emit admin-bootstrap-token`.

Drop this in at `app/core/admin_setup_token.py`, beside the rest of the admin bootstrap (`luxarch --emit
admin-bootstrap` has the table of the set), whose core imports it. The core names the file
(`SETUP_TOKEN_FILE`, its EDIT THIS); every function here takes that path and there is nothing to edit.
Reading the token in the server's log is the proof that claims an empty instance, so the file is trusted
only as this process's own private one. The standard is `luxarch --doc FLEET-ADMIN-BOOTSTRAP-STANDARD`.
"""

from __future__ import annotations

import logging
import os
import secrets
import stat
from pathlib import Path

logger = logging.getLogger(__name__)


def issue_token(path: Path) -> tuple[str, str]:
    """(the current setup token, ""), creating it if no worker has yet, or ("", why there is none).

    Written to a private temporary file and then hard-linked into place, so a second worker either
    links first or reads a complete token: never an empty file mid-write."""
    staged = path.with_name(f"{path.name}.{secrets.token_hex(8)}")
    try:
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        return "", (
            f"the token file cannot be created in {path.parent} ({exc.strerror}): set "
            "SETUP_TOKEN_FILE to a file in a writable directory"
        )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_urlsafe(32))
        os.link(staged, path)
    except FileExistsError:
        # another worker's token, or a file this process did not write (one a local user planted):
        # never replaced, so no two workers can each log a token of their own
        pass
    except OSError as exc:
        return "", (
            f"the token file cannot be written into place ({exc.strerror}): set "
            "SETUP_TOKEN_FILE to a file on a writable filesystem with hard links"
        )
    finally:
        staged.unlink(missing_ok=True)
    # read back through the check `/setup` applies, so the log never shows a token it refuses
    return token_at(path)


_NOT_OWN = (
    "the token file is not this process's own private file (a regular file it owns that no "
    "other user can read): remove it and restart"
)


def token_at(path: Path) -> tuple[str, str]:
    """(the token in `path`, "") or ("", why it holds none). Trusted only as a regular file (not a
    link, a pipe or a directory) of this process's user, private to it. Opened without blocking."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        why = f"the token file cannot be opened ({exc.strerror})"
        return "", f"{why}: remove it and restart"
    try:
        st = os.fstat(fd)
        # POSIX: a platform without owners checks the type only
        euid = getattr(os, "geteuid", None)
        if not (
            stat.S_ISREG(st.st_mode)
            and (euid is None or (st.st_uid == euid() and not st.st_mode & 0o077))
        ):
            return "", _NOT_OWN
        data = os.read(fd, 4096)
    except OSError as exc:
        why = f"the token file cannot be read ({exc.strerror})"
        return "", f"{why}: remove it and restart"
    finally:
        os.close(fd)
    try:
        token = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        token = ""
    if not token:
        return "", "the token file holds no token: remove it and restart"
    return token, ""


def read_token(path: Path) -> str:
    """The token `/setup` accepts: the one in `path` when it is trusted (`token_at`), else ""."""
    return token_at(path)[0]


def discard_token(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:  # a file another user owns in a sticky temp directory
        logger.warning(
            "admin_setup_token_not_discarded",
            extra={"path": str(path), "error": exc.strerror},
        )
