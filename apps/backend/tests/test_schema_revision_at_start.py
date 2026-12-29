"""The server starts only on a database its migrations have reached.

Migrations run at deploy, never on the server's start, so a deploy that skipped
them would run new code on the old schema: the lifespan refuses that instead. A
database ahead of the code (a rollback to an older image) still starts.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from app.core.config import DatabaseSettings
from app.crud.schema_revision_crud import (
    SchemaRevisionCRUD,
    SchemaRevisionUnreadableError,
)
from app.services.core import schema_revision_core_service as revision_service
from app.services.core.schema_revision_core_service import (
    MIGRATE_COMMAND,
    PostgresNotMovedError,
    SchemaNotCurrentError,
    SchemaRevisionCoreService,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def test_a_database_at_the_head_is_current(db: AsyncSession) -> None:
    assert await SchemaRevisionCRUD.current_revisions(db) == (
        SchemaRevisionCoreService.code_heads()
    )
    await SchemaRevisionCoreService.require_current(db)


@pytest.mark.parametrize("stored", [set(), {"8d2f6a4c1b37"}])
async def test_a_database_behind_the_head_refuses_the_start(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, stored: set[str]
) -> None:
    """No migration ran, or one release's migration is missing: refused, naming
    both revisions and the command that migrates."""

    async def _stored(_db: AsyncSession) -> set[str]:
        return stored

    monkeypatch.setattr(SchemaRevisionCRUD, "current_revisions", _stored)

    with pytest.raises(SchemaNotCurrentError) as refused:
        await SchemaRevisionCoreService.require_current(db)

    assert MIGRATE_COMMAND in str(refused.value)


async def test_a_database_that_has_not_moved_is_not_migrated(db: AsyncSession) -> None:
    """A deploy migrates before it recreates the database: refused here, prod goes on
    running on the old PostgreSQL, and the message names the command that moves it."""
    runs = await SchemaRevisionCRUD.postgres_major(db)
    await SchemaRevisionCoreService.require_postgres(db, runs)
    await SchemaRevisionCoreService.require_postgres(db, None)

    with pytest.raises(PostgresNotMovedError) as refused:
        await SchemaRevisionCoreService.require_postgres(db, runs + 1)

    assert f"PostgreSQL {runs}," in str(refused.value)
    assert f"PostgreSQL {runs + 1}." in str(refused.value)
    assert "./database.sh move" in str(refused.value)


@pytest.mark.parametrize(
    ("host", "expected"), [("timescaledb", 18), ("db.example.com", None)]
)
def test_only_the_compose_files_own_database_is_held_to_its_postgres(
    host: str, expected: int | None
) -> None:
    """A database the operator runs elsewhere may be on another PostgreSQL."""
    url = f"postgresql+asyncpg://u:p@{host}:5432/luxswirl"
    settings = DatabaseSettings(url=url, postgres_major=18)
    assert settings.expected_postgres_major == expected
    # In the server's own container, where DATABASE__URL is the server's role's.
    role = f"postgresql+asyncpg://role:p@{host}:5432/luxswirl"
    settings = DatabaseSettings(
        url=role, app_url=role, superuser_url=url, postgres_major=18
    )
    assert settings.expected_postgres_major == expected


async def test_a_role_that_cannot_read_the_table_is_not_told_no_migration_ran(
    db: AsyncSession,
) -> None:
    """A least-privilege server role that may not read alembic_version (nor see
    it, without its schema's USAGE) is told so, never "no migration", which would
    send the operator to migrate a database already at the head."""
    await db.execute(text("CREATE ROLE schema_reader_probe NOLOGIN"))
    await db.execute(text("SET LOCAL ROLE schema_reader_probe"))
    with pytest.raises(SchemaRevisionUnreadableError):
        await SchemaRevisionCRUD.current_revisions(db)
    await db.execute(text("RESET ROLE"))


def _older_release_alembic(tmp_path: Path) -> Path:
    """An older release's migrations: this build's, less its newest revision."""
    scripts = revision_service.MIGRATIONS
    # The head by its links: a file's number is not always its place among them.
    versions = ScriptDirectory(str(scripts))
    head = versions.get_revision(versions.get_current_head())
    assert head is not None
    newest = Path(head.path).name
    shutil.copytree(
        scripts,
        tmp_path / "alembic",
        ignore=shutil.ignore_patterns("__pycache__", newest),
    )
    return tmp_path / "alembic"


async def test_a_rollback_starts_on_the_newer_database(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The documented rollback (`make prod-deploy VERSION=<older> PROD_MIGRATE=`):
    an older image on a database a newer release migrated starts."""
    stored = await SchemaRevisionCRUD.current_revisions(db)
    monkeypatch.setattr(
        revision_service, "MIGRATIONS", _older_release_alembic(tmp_path)
    )
    assert SchemaRevisionCoreService.code_heads() != stored  # really the older code

    await SchemaRevisionCoreService.require_current(db)
