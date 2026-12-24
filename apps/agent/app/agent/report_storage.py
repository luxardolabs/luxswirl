"""The agent's local store of unsent results, kept from ever stopping the agent.

Every use of the SQLite file goes through `ReportStorage.run`, one at a time. A file
SQLite finds damaged (a disk that filled or failed, a copy cut short) is moved aside,
never deleted, and the use is tried again on a new one. A store that cannot be opened
at all is said once, at ERROR, and tried again at each later use: the agent reports
without it meanwhile.
"""

import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

from app.shared.logger import get_logger

logger = get_logger("luxswirl.reporter.storage")

# The most damaged files one run of the agent moves aside: past it the disk itself is
# at fault, and more of them would only fill it.
MAX_SET_ASIDE = 3
_DAMAGED = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})


class StorageUnavailableError(Exception):
    """The local store cannot be used now; it is already logged."""


def _is_damage(error: sqlite3.Error) -> bool:
    """Whether SQLite says the file itself is broken, and not only busy, full or
    out of reach. An extended code holds its primary one in the low byte."""
    code: int = getattr(error, "sqlite_errorcode", 0)
    return code & 0xFF in _DAMAGED


class ReportStorage:
    """The database file at `path`, and what is done when it fails."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._set_aside_count = 0
        self._failing = False

    def run[**P, T](self, use: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """`use(*args)`, which opens and closes the database itself (in a thread).

        Raises:
            StorageUnavailableError: The store cannot be used.
        """
        with self._lock:
            try:
                try:
                    done = use(*args, **kwargs)
                except sqlite3.Error as e:
                    if not _is_damage(e) or self._set_aside_count >= MAX_SET_ASIDE:
                        raise
                    self._set_aside()
                    done = use(*args, **kwargs)
            except (sqlite3.Error, OSError) as e:
                if not self._failing:
                    self._failing = True
                    logger.exception(
                        "The local store of unsent results cannot be used: until it "
                        "can, results the server does not take are lost",
                        extra={"db_path": str(self._path)},
                    )
                raise StorageUnavailableError from e
            if self._failing:
                self._failing = False
                logger.info(
                    "The local store of unsent results works again",
                    extra={"db_path": str(self._path)},
                )
            return done

    def _set_aside(self) -> None:
        """Move the damaged database, with its journal, to a name of its own."""
        self._set_aside_count += 1
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        aside = f"{self._path.name}.damaged-{stamp}"
        number = 1
        while self._path.with_name(aside).exists():
            number += 1
            aside = f"{self._path.name}.damaged-{stamp}-{number}"
        # The journal first: left beside a new database, it would be read into it.
        for part in ("-wal", "-shm", ""):
            old = self._path.with_name(self._path.name + part)
            if old.exists():
                old.rename(self._path.with_name(aside + part))
        logger.error(
            "The local store of unsent results is damaged: moved aside, and a new "
            "one started. The results in it were not sent",
            extra={"db_path": str(self._path), "moved_to": aside},
        )
