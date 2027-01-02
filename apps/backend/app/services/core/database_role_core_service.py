"""The role the server signs in to its database as, which is no superuser.

`DATABASE__URL` is the database's superuser in an install made with setup.sh. With
`DATABASE__APP_URL` the server gets a role of its own (`alembic/env.py`, before each
release's migrations): it owns LuxSwirl's tables, so everything the server does goes on
working, and a statement that somebody smuggled into it can neither run a program nor read
a file on the database's machine, nor touch another database or role there.
"""

import asyncio
import base64
import hashlib
import hmac
import itertools
import re
import secrets
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta

import asyncpg
from sqlalchemy import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import record_exception_in_span, spanned
from app.crud.database_role_crud import DatabaseRoleCRUD, Place, Relation
from app.crud.timescale_update_crud import TimescaleUpdateCRUD
from app.db.database import one_off_session, one_off_transaction
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.database_role")

# As PostgreSQL makes one itself.
_SCRAM_ITERATIONS = 4096
_SALT_BYTES = 16
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")
# A lock not free in time, and a deadlock with the server that still runs.
_TRY_AGAIN = frozenset({"55P03", "40P01"})
_BETWEEN_TRIES_SECONDS = 1.0
# Less than PostgreSQL's deadlock_timeout (1 s), and than a migration waits
# (db/migration_locks.py), so that in a crossing this gives way and no request does; and
# every third time longer, since an autovacuum gives way to nothing shorter.
_LOCK_WAIT, _PAST_DEADLOCK_TIMEOUT = timedelta(seconds=0.5), timedelta(seconds=1.5)


class DatabaseRoleRefusedError(RuntimeError):
    """The role cannot be made of the addresses given. Says why, and quotes no password."""


def scram_verifier(password: str, salt: bytes) -> str:
    """What PostgreSQL stores of a password (RFC 5803). Of printable ASCII alone, which is
    the same before and after the preparation that both ends give a password."""
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _SCRAM_ITERATIONS)
    client = hmac.digest(salted, b"Client Key", "sha256")
    stored = base64.b64encode(hashlib.sha256(client).digest()).decode()
    server = base64.b64encode(hmac.digest(salted, b"Server Key", "sha256")).decode()
    return (
        f"SCRAM-SHA-256${_SCRAM_ITERATIONS}:{base64.b64encode(salt).decode()}"
        f"${stored}:{server}"
    )


def _sqlstate(error: DBAPIError) -> str | None:
    state: str | None = getattr(error.orig, "sqlstate", None)
    return state


def _why(error: Exception) -> str:
    """The database's or the machine's own words, which hold no password: the driver's
    error, of which SQLAlchemy's carries the statement too."""
    cause = getattr(error, "orig", None) or error
    return str(cause).splitlines()[0] if str(cause) else type(cause).__name__


@asynccontextmanager
async def _as_superuser(owner_url: str) -> AsyncGenerator[AsyncSession]:
    async with one_off_transaction(owner_url, as_superuser=True) as db:
        await DatabaseRoleCRUD.find_only_postgres_own(db)
        yield db


class DatabaseRoleCoreService:
    """Makes the server's role, and LuxSwirl's tables its own."""

    @staticmethod
    @spanned()
    async def prepare(
        owner_url: str, app_url: str, *, wait: timedelta = timedelta(minutes=2)
    ) -> None:
        """Make the role `app_url` names, as the superuser `owner_url` names. Safe to run
        again, and beside a running server: a table that is in use is waited for, each
        `wait` at most.

        Raises:
            DatabaseRoleRefusedError: the addresses do not fit each other, or the first is
                no superuser's.
        """
        role, password = DatabaseRoleCoreService._judge(owner_url, app_url)
        async with one_off_session(owner_url) as db:
            schema = await DatabaseRoleCRUD.schema_of(db)
        async with _as_superuser(owner_url) as db:
            owner = await DatabaseRoleCRUD.signed_in_as(db)
            if not owner.superuser:
                raise DatabaseRoleRefusedError(
                    f"DATABASE__URL signs in as {owner.role}, which is no superuser and "
                    f"cannot make the role {role}. A server that is no superuser already "
                    "needs no DATABASE__APP_URL: take it out"
                )
            if await DatabaseRoleCRUD.is_superuser(db, role):
                raise DatabaseRoleRefusedError(
                    f"DATABASE__APP_URL names {role}, which is a superuser. Name a role of "
                    "LuxSwirl's own: it is made when there is none"
                )
            await DatabaseRoleCRUD.write_role(
                db, role, scram_verifier(password, secrets.token_bytes(_SALT_BYTES))
            )
            left = await DatabaseRoleCRUD.take_back_memberships(db, role)
            await DatabaseRoleCRUD.create_statement_figures(db, schema)
            await DatabaseRoleCRUD.grant(db, role, schema)
        if left:
            logger.warning(
                "The server's database role was a member of others, and is no more",
                extra={"role": role, "member_of": left},
            )
        # Before the tables change hands: another address would sign in elsewhere.
        place = owner.place._replace(schema=schema)
        await DatabaseRoleCoreService._require_same_database(app_url, role, place)
        async with _as_superuser(owner_url) as db:
            relations = await DatabaseRoleCRUD.not_yet_owned(db, role, schema)
        for relation in relations:
            await DatabaseRoleCoreService._hand_over(owner_url, role, relation, wait)
        async with _as_superuser(owner_url) as db:
            policies = await DatabaseRoleCRUD.hand_over_policies(db, role)
            for policy in policies:
                await TimescaleUpdateCRUD.alter_job(db, policy)
        logger.info(
            "The server's database role is ready",
            extra={
                "role": role,
                "handed_over": len(relations),
                "policies": len(policies),
            },
        )

    @staticmethod
    def _judge(owner_url: str, app_url: str) -> tuple[str, str]:
        """The role's name and password, from an address that can be one."""
        owner, app = make_url(owner_url), make_url(app_url)
        role, password = app.username or "", str(app.password or "")
        if not _NAME.fullmatch(role) or role.startswith("pg_"):
            raise DatabaseRoleRefusedError(
                "DATABASE__APP_URL names no role that can be made: its name is letters, "
                "digits, _ and - (luxswirl_app)"
            )
        if role == owner.username:
            raise DatabaseRoleRefusedError(
                f"DATABASE__APP_URL and DATABASE__URL both name the role {role}. The "
                "first is the server's own, which is no superuser: luxswirl_app"
            )
        if not password or not password.isascii() or not password.isprintable():
            raise DatabaseRoleRefusedError(
                "DATABASE__APP_URL needs a password, of printable ASCII characters"
            )
        return role, password

    @staticmethod
    @spanned()
    async def _require_same_database(app_url: str, role: str, place: Place) -> None:
        try:
            async with one_off_session(app_url) as db:
                there = await DatabaseRoleCRUD.signed_in_as(db)
        except (DBAPIError, asyncpg.PostgresError, OSError) as error:
            record_exception_in_span(error)
            raise DatabaseRoleRefusedError(
                f"nobody can sign in at DATABASE__APP_URL ({_why(error)}). It is "
                f"DATABASE__URL with another role and password alone ({role})"
            ) from None
        if there.place != place:
            raise DatabaseRoleRefusedError(
                "DATABASE__APP_URL leads to another database than DATABASE__URL: "
                f"they differ in the role and its password alone ({role})"
            )

    @staticmethod
    @spanned()
    async def _hand_over(
        owner_url: str, role: str, relation: Relation, wait: timedelta
    ) -> None:
        until = time.monotonic() + wait.total_seconds()
        for tried in itertools.count(1):
            try:
                async with _as_superuser(owner_url) as db:
                    await DatabaseRoleCRUD.hand_over(
                        db,
                        role,
                        relation,
                        _LOCK_WAIT if tried % 3 else _PAST_DEADLOCK_TIMEOUT,
                    )
            except DBAPIError as error:
                record_exception_in_span(error)
                if _sqlstate(error) not in _TRY_AGAIN:
                    raise
                if time.monotonic() >= until:
                    raise DatabaseRoleRefusedError(
                        "a table stayed in use, so it could not be handed over "
                        f"({relation.kind} {relation.schema}.{relation.name}). What was handed over before it is, and the "
                        "server runs as before: run this again"
                    ) from None
                await asyncio.sleep(_BETWEEN_TRIES_SECONDS)
            else:
                return
