"""CRUD for the stored form of every encrypted column, read without decrypting.

The encrypted column types decrypt as they load, so a value the configured key
cannot read fails the whole statement. These reads cast each column to text in
SQL instead (a column still typed json, before revision 011, comes back as its
text too): the caller sees the stored ciphertext and judges it row by row.
`write_stored` writes such text back as it is given, already encrypted.
"""

from collections.abc import Sequence
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    String,
    Text,
    Uuid,
    cast,
    column,
    inspect,
    select,
    table,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models.check_model import Check
from app.models.check_run_model import CheckRun
from app.models.heartbeat_model import Heartbeat
from app.models.maintenance_job_model import MaintenanceJob
from app.models.outside_watch_model import OutsideWatch
from app.models.stored_secret_model import StoredSecret

# The columns stored encrypted, by table, in the order a refusal names them.
CHECK_COLUMNS = ("target", "check_config", "connection_string_encrypted")
MAINTENANCE_JOB_COLUMNS = ("params",)
HEARTBEAT_COLUMNS = ("token",)
CHECK_RUN_COLUMNS = ("body", "result")
SECRET_COLUMNS = ("value",)
OUTSIDE_WATCH_COLUMNS = ("url",)

# Every table with encrypted columns, those columns, and the column a row is named by
# (a heartbeat has its check's id).
ENCRYPTED_TABLES: dict[str, tuple[str, ...]] = {
    "checks": CHECK_COLUMNS,
    "maintenance_jobs": MAINTENANCE_JOB_COLUMNS,
    "heartbeats": HEARTBEAT_COLUMNS,
    "check_runs": CHECK_RUN_COLUMNS,
    "stored_secrets": SECRET_COLUMNS,
    "outside_watches": OUTSIDE_WATCH_COLUMNS,
}
_ROW_KEY = {
    "checks": "id",
    "maintenance_jobs": "id",
    "heartbeats": "check_id",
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


def _has_columns(session: Session) -> bool:
    inspector = inspect(session.connection())
    for table_name, columns in (
        ("checks", CHECK_COLUMNS),
        ("maintenance_jobs", MAINTENANCE_JOB_COLUMNS),
    ):
        if not inspector.has_table(table_name):
            return False
        present = {found["name"] for found in inspector.get_columns(table_name)}
        if not set(columns) <= present:
            return False
    return True


def _text_columns(session: Session) -> frozenset[tuple[str, str]]:
    inspector = inspect(session.connection())
    found: set[tuple[str, str]] = set()
    for table_name, columns in ENCRYPTED_TABLES.items():
        if not inspector.has_table(table_name):
            continue
        for described in inspector.get_columns(table_name):
            if described["name"] in columns and isinstance(described["type"], String):
                found.add((table_name, described["name"]))
    return frozenset(found)


class EncryptedValueCRUD:
    @staticmethod
    async def text_columns(db: AsyncSession) -> frozenset[tuple[str, str]]:
        """The encrypted columns, as (table, column), stored as text in the database
        now (before revision 011, maintenance_jobs.params is still json)."""
        return await db.run_sync(_text_columns)

    @staticmethod
    async def columns_exist(db: AsyncSession) -> bool:
        """Whether the database has the encrypted columns of checks and maintenance
        jobs (an empty database, or one at an old revision, does not yet)."""
        return await db.run_sync(_has_columns)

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
