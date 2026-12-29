"""The role the server signs in to its database as, which is no superuser.

`DATABASE__URL` is the database's superuser in an install made with setup.sh. With
`DATABASE__APP_URL` the server gets a role of its own (`python -m app.migrate`, before each
release's migrations): it owns LuxSwirl's tables, so everything the server does goes on
working, and a statement that somebody smuggled into it can neither run a program nor read
a file on the database's machine, nor touch another database or role there.
"""

import asyncio
import base64
import hashlib
import hmac
import re
import secrets

from sqlalchemy import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.database_role_crud import DatabaseRoleCRUD, Place
from app.db.database import one_off_session
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.database_role")

# As PostgreSQL makes one itself.
_SCRAM_ITERATIONS = 4096
_SALT_BYTES = 16
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")
# A lock not free in time, and a deadlock with the server that still runs.
_TRY_AGAIN = frozenset({"55P03", "40P01"})
_TRIES = 30
_BETWEEN_TRIES_SECONDS = 1.0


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


class DatabaseRoleCoreService:
    """Makes the server's role, and LuxSwirl's tables its own."""

    @staticmethod
    async def prepare(owner_url: str, app_url: str) -> None:
        """Make the role `app_url` names, as the superuser `owner_url` names. Safe to run
        again, and beside a running server.

        Raises:
            DatabaseRoleRefusedError: the addresses do not fit each other, or the first is
                no superuser's.
        """
        role, password = DatabaseRoleCoreService._judge(owner_url, app_url)
        async with one_off_session(owner_url) as db:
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
            schema = owner.place.schema
            await DatabaseRoleCRUD.find_only_postgres_own(db)
            await DatabaseRoleCRUD.write_role(
                db, role, scram_verifier(password, secrets.token_bytes(_SALT_BYTES))
            )
            await DatabaseRoleCRUD.create_statement_figures(db, schema)
            await DatabaseRoleCRUD.grant(db, role, schema)
            await db.commit()
            # Before the tables change hands: another address would sign in elsewhere.
            await DatabaseRoleCoreService._require_same_database(
                app_url, role, owner.place
            )
            statements = await DatabaseRoleCRUD.not_yet_owned(db, role, schema)
            await db.commit()
            for statement in statements:
                await DatabaseRoleCoreService._hand_over(db, statement)
            policies = await DatabaseRoleCRUD.hand_over_policies(db, role)
            await db.commit()
        logger.info(
            "The server's database role is ready",
            extra={
                "role": role,
                "handed_over": len(statements),
                "policies": policies,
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
    async def _require_same_database(app_url: str, role: str, place: Place) -> None:
        async with one_off_session(app_url) as db:
            if (await DatabaseRoleCRUD.signed_in_as(db)).place != place:
                raise DatabaseRoleRefusedError(
                    "DATABASE__APP_URL leads to another database than DATABASE__URL: "
                    f"they differ in the role and its password alone ({role})"
                )

    @staticmethod
    async def _hand_over(db: AsyncSession, statement: str) -> None:
        for left in reversed(range(_TRIES)):
            try:
                await DatabaseRoleCRUD.hand_over(db, statement)
                await db.commit()
            except DBAPIError as error:
                await db.rollback()
                if _sqlstate(error) not in _TRY_AGAIN:
                    raise
                if not left:
                    raise DatabaseRoleRefusedError(
                        "a table stayed in use, so it could not be handed over "
                        f"({statement}). What was handed over before it is, and the "
                        "server runs as before: run this again"
                    ) from None
                await asyncio.sleep(_BETWEEN_TRIES_SECONDS)
            else:
                return
