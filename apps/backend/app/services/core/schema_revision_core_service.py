"""The server starts only on a database its migrations have reached.

Migrations run once at deploy, never on the server's start. A deploy that skipped
them (a plain `docker compose up` after a pull) would otherwise run new code on
the old schema: the start refuses a database that is behind, naming the command
that migrates. A database ahead of this build (a revision it does not know) is a
newer release's, which the rollback recipe runs an older image on without
migrating: it starts, with a warning.
"""

from pathlib import Path

from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.schema_revision_crud import SchemaRevisionCRUD
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.schema_revision")

# The migrations sit beside the app package: apps/backend/alembic in the repo,
# /app/alembic in the image.
MIGRATIONS = Path(__file__).resolve().parents[3] / "alembic"

MIGRATE_COMMAND = (
    "./setup.sh; by hand: docker compose --env-file <your env file> run --rm "
    "luxswirl_migrate, or, where a compose.override.yml gives luxswirl_server its "
    "database's address, a host, a network or a key: FRONT_SERVER_ADDRESS='' docker "
    "compose --env-file <your env file> run --rm luxswirl_server "
    "alembic -c /app/alembic.ini upgrade head"
)


class SchemaNotCurrentError(RuntimeError):
    """The database is behind the migrations this code was built with."""


class SchemaRevisionCoreService:
    """Judges the database's revision against the code's."""

    @staticmethod
    def _scripts() -> ScriptDirectory:
        return ScriptDirectory(str(MIGRATIONS))

    @staticmethod
    def code_heads() -> set[str]:
        """The head revision(s) of the migrations this build ships."""
        return set(SchemaRevisionCoreService._scripts().get_heads())

    @staticmethod
    async def require_current(db: AsyncSession) -> None:
        """Refuse a database behind this build's migrations: no migration ran,
        or it is at a revision this build knows that is not its head.

        A revision this build does not know is a newer release's (a rollback):
        the start goes on, with a warning.

        Raises:
            SchemaNotCurrentError: naming both revisions and the migrate command.
        """
        stored = await SchemaRevisionCRUD.current_revisions(db)
        scripts = SchemaRevisionCoreService._scripts()
        heads = set(scripts.get_heads())
        if stored == heads:
            return
        unknown = set()
        for revision in stored:
            try:
                known = scripts.get_revision(revision) is not None
            except CommandError:
                known = False
            if not known:
                unknown.add(revision)
        if stored and unknown == stored:
            logger.warning(
                "Database is ahead of this build: a newer release migrated it",
                extra={"database": sorted(stored), "build": sorted(heads)},
            )
            return
        raise SchemaNotCurrentError(
            f"the database is at {sorted(stored) or 'no migration'}, this "
            f"build needs {sorted(heads)}: migrate first ({MIGRATE_COMMAND})"
        )
