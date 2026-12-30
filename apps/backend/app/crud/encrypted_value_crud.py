"""CRUD for the stored form of every encrypted column, read without decrypting.

The encrypted column types decrypt as they load, so a value the configured key
cannot read fails the whole statement. These reads cast each column to text in
SQL instead (a column still typed json, before revision 011, comes back as its
text too): the caller sees the stored ciphertext and judges it row by row.
`write_stored` writes such text back as it is given, already encrypted.
"""

import re
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    String,
    Text,
    Uuid,
    cast,
    column,
    func,
    inspect,
    select,
    table,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models.check_model import Check
from app.models.check_run_model import CheckRun
from app.models.heartbeat_group_model import HeartbeatGroup
from app.models.heartbeat_model import Heartbeat
from app.models.maintenance_job_model import MaintenanceJob
from app.models.outside_watch_model import OutsideWatch
from app.models.stored_secret_model import StoredSecret

# The columns stored encrypted, by table, in the order a refusal names them.
CHECK_COLUMNS = ("target", "check_config", "connection_string_encrypted")
MAINTENANCE_JOB_COLUMNS = ("params",)
HEARTBEAT_COLUMNS = ("token",)
HEARTBEAT_GROUP_COLUMNS = ("key",)
CHECK_RUN_COLUMNS = ("body", "result")
SECRET_COLUMNS = ("value",)
OUTSIDE_WATCH_COLUMNS = ("url",)

# Every table with encrypted columns, those columns, and the column a row is named by
# (a heartbeat has its check's id).
ENCRYPTED_TABLES: dict[str, tuple[str, ...]] = {
    "checks": CHECK_COLUMNS,
    "maintenance_jobs": MAINTENANCE_JOB_COLUMNS,
    "heartbeats": HEARTBEAT_COLUMNS,
    "heartbeat_groups": HEARTBEAT_GROUP_COLUMNS,
    "check_runs": CHECK_RUN_COLUMNS,
    "stored_secrets": SECRET_COLUMNS,
    "outside_watches": OUTSIDE_WATCH_COLUMNS,
}
_ROW_KEY = {
    "checks": "id",
    "maintenance_jobs": "id",
    "heartbeats": "check_id",
    "heartbeat_groups": "id",
    "check_runs": "id",
    "stored_secrets": "id",
    "outside_watches": "id",
}


def _limit(model_column: ColumnElement[Any]) -> int | None:
    """The most characters ``model_column`` stores; None for unbounded text."""
    length = getattr(model_column.type, "length", None)
    return length if isinstance(length, int) else None


# The most characters each encrypted column stores (None: unbounded), by table.
COLUMN_LIMITS: dict[str, dict[str, int | None]] = {
    "checks": {name: _limit(Check.__table__.c[name]) for name in CHECK_COLUMNS},
    "maintenance_jobs": {
        name: _limit(MaintenanceJob.__table__.c[name])
        for name in MAINTENANCE_JOB_COLUMNS
    },
    "heartbeats": {
        name: _limit(Heartbeat.__table__.c[name]) for name in HEARTBEAT_COLUMNS
    },
    "heartbeat_groups": {
        name: _limit(HeartbeatGroup.__table__.c[name])
        for name in HEARTBEAT_GROUP_COLUMNS
    },
    "check_runs": {
        name: _limit(CheckRun.__table__.c[name]) for name in CHECK_RUN_COLUMNS
    },
    "stored_secrets": {
        name: _limit(StoredSecret.__table__.c[name]) for name in SECRET_COLUMNS
    },
    "outside_watches": {
        name: _limit(OutsideWatch.__table__.c[name]) for name in OUTSIDE_WATCH_COLUMNS
    },
}

# The encrypted columns as plain text: a write through these stores exactly the
# value given, which the encrypted types would encrypt a second time.
_STORED_TABLES = {
    name: table(
        name, column(_ROW_KEY[name], Uuid()), *(column(c, Text()) for c in columns)
    )
    for name, columns in ENCRYPTED_TABLES.items()
}


class StoredRow(NamedTuple):
    """One row's id and its encrypted columns as stored (None where null)."""

    id: UUID
    values: tuple[str | None, ...]


# How COPY writes a character that would end a value or its row, and a null.
_ESCAPED = re.compile(r"\\(.)", re.DOTALL)
_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
_NULL = "\\N"


def _copied_row(line: bytearray) -> StoredRow:
    """A line of COPY's text format: the row's id, then its columns."""
    row_id, *values = line.decode().split("\t")
    return StoredRow(
        UUID(row_id),
        tuple(
            None
            if value == _NULL
            else _ESCAPED.sub(lambda found: _ESCAPES.get(found[1], found[1]), value)
            for value in values
        ),
    )


class _CopiedRows:
    """Reads a copy as it comes, and holds of it what has come of the next line."""

    def __init__(self, take: Callable[[StoredRow], None]) -> None:
        self._take = take
        self._rest = bytearray()
        # The first error, for once the copy has ended: asyncpg never comes back from
        # one whose reader raises. Nothing after it is looked at.
        self.failed: Exception | None = None

    async def read(self, chunk: bytes) -> None:
        if self.failed is not None:
            return
        try:
            self._read(chunk)
        # swallowed-exceptions: whoever began the copy raises it once the copy has ended.
        except Exception as error:
            self.failed = error
            self._rest.clear()

    def _read(self, chunk: bytes) -> None:
        # Each row ends in a newline, the last one too.
        begins, looked_at = 0, len(self._rest)
        self._rest += chunk
        while (ends := self._rest.find(b"\n", max(begins, looked_at))) >= 0:
            self._take(_copied_row(self._rest[begins:ends]))
            begins = ends + 1
        del self._rest[:begins]


def _has_columns(session: Session, schema: str | None = None) -> bool:
    inspector = inspect(session.connection())
    for table_name, columns in (
        ("checks", CHECK_COLUMNS),
        ("maintenance_jobs", MAINTENANCE_JOB_COLUMNS),
    ):
        if not inspector.has_table(table_name, schema=schema):
            return False
        present = {
            found["name"] for found in inspector.get_columns(table_name, schema=schema)
        }
        if not set(columns) <= present:
            return False
    return True


def _text_columns(
    session: Session, schema: str | None = None
) -> frozenset[tuple[str, str]]:
    inspector = inspect(session.connection())
    found: set[tuple[str, str]] = set()
    for table_name, columns in ENCRYPTED_TABLES.items():
        if not inspector.has_table(table_name, schema=schema):
            continue
        for described in inspector.get_columns(table_name, schema=schema):
            if described["name"] in columns and isinstance(described["type"], String):
                found.add((table_name, described["name"]))
    return frozenset(found)


class EncryptedValueCRUD:
    @staticmethod
    async def text_columns(
        db: AsyncSession, schema: str | None = None
    ) -> frozenset[tuple[str, str]]:
        """The encrypted columns, as (table, column), stored as text in the database
        now (before revision 011, maintenance_jobs.params is still json). Of the tables
        the session finds, or of those in ``schema``."""
        return await db.run_sync(_text_columns, schema)

    @staticmethod
    async def columns_exist(db: AsyncSession, schema: str | None = None) -> bool:
        """Whether the database has the encrypted columns of checks and maintenance
        jobs (an empty database, or one at an old revision, does not yet). In the tables
        the session finds, or in those in ``schema``."""
        return await db.run_sync(_has_columns, schema)

    @staticmethod
    async def copy_rows(
        db: AsyncSession,
        schema: str,
        table_name: str,
        take: Callable[[StoredRow], None],
    ) -> None:
        """Give ``take`` every row of ``table_name``, one of ``ENCRYPTED_TABLES``, in
        ``schema``, with its encrypted columns as stored.

        For the database's superuser, on a table that is the server's role's. That role
        can put a view in its place, or a cast or an index on it, whose function a SELECT
        would run with every right. COPY of a table, as pg_dump reads one, runs none of
        them, and refuses a view.
        """
        rows = _CopiedRows(take)
        raw = await (await db.connection()).get_raw_connection()
        driver = raw.driver_connection
        if driver is None:
            raise RuntimeError("the session has no connection to copy from")
        await driver.copy_from_table(
            table_name,
            schema_name=schema,
            columns=[_ROW_KEY[table_name], *ENCRYPTED_TABLES[table_name]],
            output=rows.read,
        )
        if rows.failed is not None:
            raise rows.failed

    @staticmethod
    async def wait_at_most(db: AsyncSession, wait: timedelta) -> None:
        """Have each statement of this transaction wait for a table's lock no longer."""
        milliseconds = f"{wait // timedelta(milliseconds=1)}ms"
        await db.execute(select(func.set_config("lock_timeout", milliseconds, True)))

    @staticmethod
    async def check_page(
        db: AsyncSession, *, skip: UUID | None, limit: int
    ) -> Sequence[StoredRow]:
        """Up to ``limit`` checks after the id ``skip`` (the last of the page before), by id, each with
        ``CHECK_COLUMNS`` as stored."""
        stmt = select(
            Check.id,
            cast(Check.target, Text),
            cast(Check.check_config, Text),
            cast(Check.connection_string_encrypted, Text),
        ).order_by(Check.id)
        if skip is not None:
            stmt = stmt.where(Check.id > skip)
        result = await db.execute(stmt.limit(limit))
        return [StoredRow(row[0], tuple(row[1:])) for row in result.all()]

    @staticmethod
    async def job_page(
        db: AsyncSession, *, skip: UUID | None, limit: int
    ) -> Sequence[StoredRow]:
        """Up to ``limit`` maintenance jobs after the id ``skip``, by id, each with
        ``MAINTENANCE_JOB_COLUMNS`` as stored, whatever their status."""
        stmt = select(MaintenanceJob.id, cast(MaintenanceJob.params, Text)).order_by(
            MaintenanceJob.id
        )
        if skip is not None:
            stmt = stmt.where(MaintenanceJob.id > skip)
        result = await db.execute(stmt.limit(limit))
        return [StoredRow(row[0], (row[1],)) for row in result.all()]

    @staticmethod
    async def heartbeat_page(
        db: AsyncSession, *, skip: UUID | None, limit: int
    ) -> Sequence[StoredRow]:
        """Up to ``limit`` heartbeats after the check id ``skip``, by it, each with
        ``HEARTBEAT_COLUMNS`` as stored."""
        stmt = select(Heartbeat.check_id, cast(Heartbeat.token, Text)).order_by(
            Heartbeat.check_id
        )
        if skip is not None:
            stmt = stmt.where(Heartbeat.check_id > skip)
        result = await db.execute(stmt.limit(limit))
        return [StoredRow(row[0], (row[1],)) for row in result.all()]

    @staticmethod
    async def heartbeat_group_page(
        db: AsyncSession, *, skip: UUID | None, limit: int
    ) -> Sequence[StoredRow]:
        """Up to ``limit`` heartbeat groups after the id ``skip``, by it, each with
        ``HEARTBEAT_GROUP_COLUMNS`` as stored."""
        stmt = select(HeartbeatGroup.id, cast(HeartbeatGroup.key, Text)).order_by(
            HeartbeatGroup.id
        )
        if skip is not None:
            stmt = stmt.where(HeartbeatGroup.id > skip)
        result = await db.execute(stmt.limit(limit))
        return [StoredRow(row[0], (row[1],)) for row in result.all()]

    @staticmethod
    async def check_run_page(
        db: AsyncSession, *, skip: UUID | None, limit: int
    ) -> Sequence[StoredRow]:
        """Up to ``limit`` check runs after the id ``skip``, by id, each with
        ``CHECK_RUN_COLUMNS`` as stored."""
        stmt = select(
            CheckRun.id, cast(CheckRun.body, Text), cast(CheckRun.result, Text)
        ).order_by(CheckRun.id)
        if skip is not None:
            stmt = stmt.where(CheckRun.id > skip)
        result = await db.execute(stmt.limit(limit))
        return [StoredRow(row[0], tuple(row[1:])) for row in result.all()]

    @staticmethod
    async def secret_page(
        db: AsyncSession, *, skip: UUID | None, limit: int
    ) -> Sequence[StoredRow]:
        """Up to ``limit`` stored secrets after the id ``skip``, by it, each with
        ``SECRET_COLUMNS`` as stored."""
        stmt = select(StoredSecret.id, cast(StoredSecret.value, Text)).order_by(
            StoredSecret.id
        )
        if skip is not None:
            stmt = stmt.where(StoredSecret.id > skip)
        result = await db.execute(stmt.limit(limit))
        return [StoredRow(row[0], (row[1],)) for row in result.all()]

    @staticmethod
    async def outside_watch_page(
        db: AsyncSession, *, skip: UUID | None, limit: int
    ) -> Sequence[StoredRow]:
        """The outside watch, unless its id is ``skip``, with
        ``OUTSIDE_WATCH_COLUMNS`` as stored."""
        stmt = select(OutsideWatch.id, cast(OutsideWatch.url, Text)).order_by(
            OutsideWatch.id
        )
        if skip is not None:
            stmt = stmt.where(OutsideWatch.id > skip)
        result = await db.execute(stmt.limit(limit))
        return [StoredRow(row[0], (row[1],)) for row in result.all()]

    @staticmethod
    async def write_stored(
        db: AsyncSession, table_name: str, row_id: UUID, values: dict[str, str]
    ) -> None:
        """Store ``values`` (column: the text to store, already encrypted) in
        the row ``row_id`` of ``table_name``, one of ``ENCRYPTED_TABLES``."""
        stored = _STORED_TABLES[table_name]
        await db.execute(
            update(stored)
            .where(stored.c[_ROW_KEY[table_name]] == row_id)
            .values(**values)
        )
