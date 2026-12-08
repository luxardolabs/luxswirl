"""The server starts only on a database migrated to the code's head.

Migrations run once at deploy, never on the server's start. A deploy that skipped
them (a plain `docker compose up` after a pull) would otherwise run new code on
the old schema: the start refuses instead, naming the command that migrates.
"""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.schema_revision_crud import SchemaRevisionCRUD

# alembic.ini sits beside the app package: apps/backend/ in the repo, /app in the image.
ALEMBIC_INI = Path(__file__).resolve().parents[3] / "alembic.ini"

MIGRATE_COMMAND = (
    "docker compose run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head"
)


class SchemaNotCurrentError(RuntimeError):
    """The database is not at the migration head this code was built for."""


class SchemaRevisionCoreService:
    """Judges the database's revision against the code's."""

    @staticmethod
    def code_heads() -> set[str]:
        """The head revision(s) of the migrations this build ships."""
        config = Config(str(ALEMBIC_INI))
        config.set_main_option("script_location", str(ALEMBIC_INI.parent / "alembic"))
        return set(ScriptDirectory.from_config(config).get_heads())

    @staticmethod
    async def require_current(db: AsyncSession) -> None:
        """Refuse a database not migrated to this code's head.

        Raises:
            SchemaNotCurrentError: naming both revisions and the migrate command.
        """
        stored = await SchemaRevisionCRUD.current_revisions(db)
        heads = SchemaRevisionCoreService.code_heads()
        if stored != heads:
            raise SchemaNotCurrentError(
                f"the database is at {sorted(stored) or 'no migration'}, this "
                f"build needs {sorted(heads)}: migrate first ({MIGRATE_COMMAND})"
            )
