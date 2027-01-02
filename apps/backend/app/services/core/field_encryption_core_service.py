"""FieldEncryptionCoreService: the check that the configured field-encryption
key reads every stored encrypted value, run before migrations and at startup.

A server started under the wrong SECURITY__FIELD_ENCRYPTION_KEY would serve
500s on every read of a check and write new rows the right key then refuses,
and a migration run under it would rewrite values under it. So before either
writes anything, every stored encrypted value (each check's columns, each
maintenance job's params, each heartbeat's token, each heartbeat group's key, each
stored secret, the outside watch's address) is decrypted, and one that does not decrypt
stops it with its table, column and row named.

When several keys wrote the database, `reencrypt_from` is the repair: given
every other key at once, it re-encrypts each value they wrote under the
configured one (and encrypts any value still stored in plaintext), refusing,
with nothing written, while some value decrypts under none of them.
"""

from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from uuid import UUID

import asyncpg
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.encrypted_types import (
    canonical_key,
    decrypt_with,
    decrypts,
    encrypt_for_storage,
    fernet_key_error,
    holds_token,
)
from app.core.exceptions import (
    UnreadableEncryptedValuesException,
    ValidationException,
)
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.database_role_crud import DatabaseRoleCRUD
from app.crud.encrypted_value_crud import (
    COLUMN_LIMITS,
    ENCRYPTED_TABLES,
    EncryptedValueCRUD,
    StoredRow,
)
from app.db.database import one_off_session
from app.schemas.field_encryption_schema import ReencryptionReport
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.field_encryption")

# Rows read per statement, and the most a refusal names.
_PAGE = 1000
_NAMED = 20

_GUIDE = (
    "(see 'Server refuses to start: encrypted values do not decrypt' in "
    "docs/guides/troubleshooting.md)"
)
# The key decrypts nothing stored: it is not this database's.
_SET_THE_KEY = (
    "Set SECURITY__FIELD_ENCRYPTION_KEY to the key this database was written "
    f"with and start again {_GUIDE}."
)
# The key decrypts some values and not others: several keys wrote this database,
# and nothing here can tell which is the right one, or how many there were.
_SEVERAL_KEYS = (
    "More than one key wrote this database. Before you change "
    "SECURITY__FIELD_ENCRYPTION_KEY, keep a copy of the key it holds now: values "
    "here were written under it. Then start under the key the server has always "
    "used; each value it still names was written under another key, which "
    "still reads it: give every other key this server ever ran under to "
    f"`python -m app.scripts.reencrypt_fields` {_GUIDE}."
)


def _named(names: list[str]) -> str:
    shown = ", ".join(names[:_NAMED])
    if len(names) > _NAMED:
        shown += f", and {len(names) - _NAMED} more"
    return shown


def _usable_keys(given: Sequence[str]) -> list[str]:
    """``given`` as Fernet reads them, without repeats or the configured key.

    Raises:
        ValidationException: One is not a Fernet key (named by its place: a
            mistyped key is nearly the key).
    """
    configured = canonical_key(settings.security.field_encryption_key)
    keys: list[str] = []
    for place, key in enumerate((key.strip() for key in given), start=1):
        refused = fernet_key_error(key)
        if refused is not None:
            raise ValidationException(
                f"Other key {place} of {len(given)} is refused: {refused}"
            )
        if (key := canonical_key(key)) != configured and key not in keys:
            keys.append(key)
    return keys


def _read_under(keys: list[str], stored: str) -> tuple[str, int]:
    """What ``stored`` holds, and how many layers of ``keys`` were read to it.

    A release that read a value it could not decrypt as its own ciphertext could
    save it again, a token within a token, so a token found inside is read too.
    What is returned is still a token when none of ``keys`` reads it.
    """
    value, layers = stored, 0
    while layers == 0 or holds_token(value):
        read = next(
            (text for key in keys if (text := decrypt_with(key, value)) is not None),
            None,
        )
        if read is None:
            break
        value, layers = read, layers + 1
    return value, layers


@dataclass
class _Tally:
    """The values the configured key decrypted, and the tokens it could not.

    A value stored before encryption (not shaped as a token) reads under any
    key, so it counts toward neither: only a decrypted token shows the key is
    this database's.
    """

    decrypted: int = 0
    unreadable: list[str] = field(default_factory=list)

    def judge(self, table: str, columns: tuple[str, ...], row: StoredRow) -> None:
        for column, stored in zip(columns, row.values, strict=True):
            if stored is None:
                continue
            if decrypts(stored):
                self.decrypted += 1
            elif holds_token(stored):
                self.unreadable.append(f"{table}.{column} id={row.id}")

    def refusal(self) -> str:
        """The refusal's message: the verdict, the values named, the repair.

        Only a key that decrypts nothing is judged: when it decrypts some
        values and not others, which key is right is the operator's to say
        (a count of rows or values cannot), so the message states what each
        key reads and advises removing nothing.
        """
        count = len(self.unreadable)
        if self.decrypted == 0:
            verdict = (
                "SECURITY__FIELD_ENCRYPTION_KEY is not this database's key: "
                f"none of the {count} stored encrypted values decrypt under it"
            )
            repair = _SET_THE_KEY
        else:
            verdict = (
                f"{count} stored encrypted values do not decrypt under "
                f"SECURITY__FIELD_ENCRYPTION_KEY ({self.decrypted} do)"
            )
            repair = _SEVERAL_KEYS
        return f"{verdict}: {_named(self.unreadable)}. {repair}"


def _refuse_unreadable(tally: _Tally) -> None:
    if not tally.unreadable:
        return
    message = tally.refusal()
    logger.error(
        "Refused: stored encrypted values do not decrypt",
        extra={"detail": message},
    )
    raise UnreadableEncryptedValuesException(message)


class KeyNotJudgedError(RuntimeError):
    """The stored values could not be read, so nobody knows whether the key is this
    database's. Says why."""


# As long as the server's role waits for a table to be handed over.
_LOCK_WAIT = timedelta(minutes=2)
_LOCK_NOT_AVAILABLE = "55P03"


@asynccontextmanager
async def _waiting_at_most(db: AsyncSession, wait: timedelta) -> AsyncGenerator[None]:
    """Say in words that a table with encrypted values stayed locked for `wait`."""
    await EncryptedValueCRUD.wait_at_most(db, wait)
    try:
        yield
    except (DBAPIError, asyncpg.PostgresError) as error:
        cause = getattr(error, "orig", None) or error
        if getattr(cause, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
            raise
        raise KeyNotJudgedError(
            "a table whose stored values the encryption key is judged on stayed locked "
            f"for {wait.total_seconds():g} seconds. Once what holds it has ended (a "
            "VACUUM FULL, a restore), run this again"
        ) from None


_Page = Callable[..., Awaitable[Sequence[StoredRow]]]


async def _stored_rows(
    db: AsyncSession,
) -> AsyncIterator[tuple[str, tuple[str, ...], StoredRow]]:
    """Every row holding encrypted columns, as (table, its columns, the row)."""
    pages: dict[str, _Page] = {
        "checks": EncryptedValueCRUD.check_page,
        "maintenance_jobs": EncryptedValueCRUD.job_page,
    }
    # A database older than one of these has no such table.
    present = {table for table, _ in await EncryptedValueCRUD.text_columns(db)}
    if "heartbeats" in present:
        pages["heartbeats"] = EncryptedValueCRUD.heartbeat_page
    if "heartbeat_groups" in present:
        pages["heartbeat_groups"] = EncryptedValueCRUD.heartbeat_group_page
    if "check_runs" in present:
        pages["check_runs"] = EncryptedValueCRUD.check_run_page
    if "stored_secrets" in present:
        pages["stored_secrets"] = EncryptedValueCRUD.secret_page
    if "outside_watches" in present:
        pages["outside_watches"] = EncryptedValueCRUD.outside_watch_page
    for table, read_page in pages.items():
        columns = ENCRYPTED_TABLES[table]
        after: UUID | None = None
        while page := await read_page(db, skip=after, limit=_PAGE):
            for row in page:
                yield table, columns, row
            after = page[-1].id


class FieldEncryptionCoreService:
    @staticmethod
    async def require_readable(db: AsyncSession) -> None:
        """Refuse when the configured key cannot read a stored encrypted value.

        Raises:
            UnreadableEncryptedValuesException: Some stored value does not
                decrypt under the configured key. The message names up to 20
                of them as ``table.column id=<row>``, how many there are, and
                whether the key decrypted any value at all (none: it is not
                this database's key).
        """
        tally = _Tally()
        async for table, columns, row in _stored_rows(db):
            tally.judge(table, columns, row)
        _refuse_unreadable(tally)

    @staticmethod
    @spanned()
    async def require_readable_before_migrating(
        db: AsyncSession, *, wait: timedelta = _LOCK_WAIT
    ) -> None:
        """``require_readable``, for a migration run: a database without the
        encrypted columns yet (empty, or at an old revision) holds nothing to
        judge.

        Raises:
            UnreadableEncryptedValuesException: As ``require_readable``.
            KeyNotJudgedError: A table stayed locked for ``wait``.
        """
        async with _waiting_at_most(db, wait):
            if await EncryptedValueCRUD.columns_exist(db):
                await FieldEncryptionCoreService.require_readable(db)

    @staticmethod
    @spanned()
    async def require_readable_before_preparing(
        url: str, *, wait: timedelta = _LOCK_WAIT
    ) -> None:
        """``require_readable_before_migrating``, before the database's superuser, whose
        address ``url`` is, updates TimescaleDB and makes the server's role: nobody else
        can read the tables whoever has them, and whatever password that role has now.

        Any other role's address is let by: it can do neither, so nothing is written
        before the migrations' own check.

        Raises:
            UnreadableEncryptedValuesException: As ``require_readable``.
            KeyNotJudgedError: A table stayed locked for ``wait``, or is not as
                LuxSwirl made it.
        """
        async with one_off_session(url) as db:
            schema = await DatabaseRoleCRUD.schema_of(db)
        async with one_off_session(url, as_superuser=True) as db:
            await DatabaseRoleCRUD.find_only_postgres_own(db)
            if not (await DatabaseRoleCRUD.signed_in_as(db)).superuser:
                return
            tally = _Tally()
            async with _waiting_at_most(db, wait):
                for table in await FieldEncryptionCoreService._tables_in(db, schema):
                    await FieldEncryptionCoreService._judge_table(
                        db, schema, table, tally
                    )
        _refuse_unreadable(tally)

    @staticmethod
    @spanned()
    async def _tables_in(db: AsyncSession, schema: str) -> list[str]:
        """The tables with encrypted values that are there; none in a database older
        than the encryption."""
        if not await EncryptedValueCRUD.columns_exist(db, schema):
            return []
        # The two that this found, one of which may still be typed json.
        found = {"checks", "maintenance_jobs"}
        found |= {t for t, _ in await EncryptedValueCRUD.text_columns(db, schema)}
        return [table for table in ENCRYPTED_TABLES if table in found]

    @staticmethod
    @spanned()
    async def _judge_table(
        db: AsyncSession, schema: str, table: str, tally: _Tally
    ) -> None:
        judge = partial(tally.judge, table, ENCRYPTED_TABLES[table])
        try:
            await EncryptedValueCRUD.copy_rows(db, schema, table, judge)
        except ValueError as exc:
            record_exception_in_span(exc)
            raise KeyNotJudgedError(
                f"a row of {schema}.{table} has an id that is no UUID, so that table is "
                "not the one LuxSwirl made"
            ) from None

    @staticmethod
    @spanned()
    async def reencrypt_from(
        db: AsyncSession, other_keys: Sequence[str]
    ) -> ReencryptionReport:
        """Re-encrypt under the configured key every stored value one of
        ``other_keys`` wrote, and encrypt every value stored in plaintext.

        The keys are taken together because a value none of them reads refuses
        the run: one key at a time could never repair a database three wrote.
        Every value is judged before anything is written, so a refused run
        changes nothing. A value the configured key decrypts is left byte for
        byte, so a second run writes nothing. A plaintext value whose token
        would not fit its column is left and named.

        Raises:
            ValidationException: One of ``other_keys`` is not a Fernet key.
            UnreadableEncryptedValuesException: Some stored value decrypts
                under no key given; the message names every one, since rows
                are removed by that list alone.
        """
        keys = _usable_keys(other_keys)
        every_key = [canonical_key(settings.security.field_encryption_key), *keys]

        already = 0
        reencrypted: list[str] = []
        encrypted: list[str] = []
        too_long: list[str] = []
        unreadable: list[str] = []
        writes: list[tuple[str, UUID, dict[str, str]]] = []
        text_columns = await EncryptedValueCRUD.text_columns(db)
        async for table, columns, row in _stored_rows(db):
            values: dict[str, str] = {}
            for column, stored in zip(columns, row.values, strict=True):
                if stored is None:
                    continue
                name = f"{table}.{column} id={row.id}"
                if (table, column) not in text_columns:
                    continue  # not yet text: the revision that makes it text encrypts it
                plaintext, layers = _read_under(every_key, stored)
                if holds_token(plaintext):
                    unreadable.append(name)
                    continue
                if layers == 1 and decrypts(stored):
                    already += 1
                    continue
                outcome = reencrypted if layers else encrypted
                token = encrypt_for_storage(plaintext)
                limit = COLUMN_LIMITS[table][column]
                if limit is not None and len(token) > limit:
                    too_long.append(name)
                    continue
                values[column] = token
                outcome.append(name)
            if values:
                writes.append((table, row.id, values))

        if unreadable:
            names = "\n".join(f"  {name}" for name in unreadable)
            message = (
                f"{len(unreadable)} stored encrypted values decrypt under no key "
                "given: neither SECURITY__FIELD_ENCRYPTION_KEY nor the "
                f"{len(keys)} other key(s) read them:\n{names}\n"
                "Nothing was changed. Another key wrote them: run this again with "
                f"every key this server ever ran under {_GUIDE}."
            )
            logger.error(
                "Re-encryption refused",
                extra={"unreadable": len(unreadable), "other_keys": len(keys)},
            )
            raise UnreadableEncryptedValuesException(message)

        for table, row_id, values in writes:
            await EncryptedValueCRUD.write_stored(db, table, row_id, values)
        logger.warning(
            "Re-encrypted stored values under the configured key",
            extra={
                "reencrypted": len(reencrypted),
                "encrypted": len(encrypted),
                "left_too_long": len(too_long),
                "already_readable": already,
            },
        )
        return ReencryptionReport(
            other_keys=len(keys),
            already_readable=already,
            reencrypted=reencrypted,
            encrypted=encrypted,
            left_too_long=too_long,
        )
