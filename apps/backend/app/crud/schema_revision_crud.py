"""The database's migration revision, as alembic recorded it."""

from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

# PostgreSQL's undefined_table: no alembic_version this role can see.
_UNDEFINED_TABLE = "42P01"


class SchemaRevisionUnreadableError(RuntimeError):
    """alembic_version exists, and this role may not read it."""


class SchemaRevisionCRUD:
    """Reads alembic's own bookkeeping table, and what PostgreSQL it is on."""

    @staticmethod
    async def postgres_major(db: AsyncSession) -> int:
        """The server's major version: 18 for 18.7."""
        number = await db.scalar(text("SHOW server_version_num"))
        return int(number) // 10_000

    @staticmethod
    async def current_revisions(db: AsyncSession) -> set[str]:
        """Every revision `alembic_version` holds; empty when no migration ran.

        Raises:
            SchemaRevisionUnreadableError: the table exists in the database, and
                this role may not read it (a role without the schema's USAGE sees
                no table at all): that says nothing of the revision.
        """
        try:
            async with db.begin_nested():
                result = await db.execute(
                    text("SELECT version_num FROM alembic_version")
                )
                return {str(row[0]) for row in result.all()}
        except ProgrammingError as exc:
            state = getattr(exc.orig, "sqlstate", None) or getattr(
                exc.orig, "pgcode", None
            )
            if state != _UNDEFINED_TABLE:
                raise
        # pg_class lists every relation whatever this role may read.
        exists = await db.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class "
                "WHERE relname = 'alembic_version' AND relkind = 'r')"
            )
        )
        if exists:
            raise SchemaRevisionUnreadableError(
                "alembic_version exists, but the server's database role may not "
                "read it: grant the role SELECT on it (and USAGE on its schema)"
            )
        return set()
