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

from app.core.telemetry import spanned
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


class PostgresNotMovedError(RuntimeError):
    """The database is on another PostgreSQL than this deployment runs on."""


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
    @spanned()
    async def require_postgres(db: AsyncSession, major: int | None) -> None:
        """Refuse to migrate a database that has yet to move to PostgreSQL `major`.

        A deploy migrates before it recreates the database's container. Without this
        it would stop the old one, and the new one does not start on its data.

        Raises:
            PostgresNotMovedError: naming both, and the command that moves it.
        """
        if major is None:
            return
        runs = await SchemaRevisionCRUD.postgres_major(db)
        if runs != major:
            raise PostgresNotMovedError(
                f"the database is on PostgreSQL {runs}, and this release's compose.yml "
                f"runs PostgreSQL {major}. Move it first, where the database runs: "
                "./database.sh move (docs/deployment/installation.md, Upgrading). "
                "Nothing was changed"
            )

    @staticmethod
    def _is_newer(stored: set[str]) -> bool:
        """Whether this build knows none of these revisions, which is a newer release's
        database. One with no revision is not."""
        scripts = SchemaRevisionCoreService._scripts()
        for revision in stored:
            try:
                if scripts.get_revision(revision) is not None:
                    return False
            # swallowed-exceptions: alembic's word for a revision it does not know.
            except CommandError:
                continue
        return bool(stored)

    @staticmethod
    @spanned()
    async def is_ahead(db: AsyncSession) -> bool:
        """Whether a newer release migrated the database: the server starts on it, and
        no migration of this build can run there."""
        return SchemaRevisionCoreService._is_newer(
            await SchemaRevisionCRUD.current_revisions(db)
        )

    @staticmethod
    @spanned()
    async def require_current(db: AsyncSession) -> None:
        """Refuse a database behind this build's migrations: no migration ran,
        or it is at a revision this build knows that is not its head.

        A revision this build does not know is a newer release's (a rollback):
        the start goes on, with a warning.

        Raises:
            SchemaNotCurrentError: naming both revisions and the migrate command.
        """
        stored = await SchemaRevisionCRUD.current_revisions(db)
        heads = SchemaRevisionCoreService.code_heads()
        if stored == heads:
            return
        if SchemaRevisionCoreService._is_newer(stored):
            logger.warning(
                "Database is ahead of this build: a newer release migrated it",
                extra={"database": sorted(stored), "build": sorted(heads)},
            )
            return
        raise SchemaNotCurrentError(
            f"the database is at {sorted(stored) or 'no migration'}, this "
            f"build needs {sorted(heads)}: migrate first ({MIGRATE_COMMAND})"
        )
