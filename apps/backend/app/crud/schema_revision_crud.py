"""The database's migration revision, as alembic recorded it."""

from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession


class SchemaRevisionCRUD:
    """Reads alembic's own bookkeeping table."""

    @staticmethod
    async def current_revisions(db: AsyncSession) -> set[str]:
        """Every revision `alembic_version` holds; empty when no migration ran
        (the table is missing on a database nothing migrated)."""
        try:
            async with db.begin_nested():
                result = await db.execute(
                    text("SELECT version_num FROM alembic_version")
                )
                return {str(row[0]) for row in result.all()}
        except ProgrammingError:
            return set()
