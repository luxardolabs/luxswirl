"""The server starts only on a database migrated to the code's head.

Migrations run at deploy, never on the server's start, so a deploy that skipped
them would run new code on the old schema: the lifespan refuses that instead.
"""

from __future__ import annotations

import pytest
from app.crud.schema_revision_crud import SchemaRevisionCRUD
from app.services.core.schema_revision_core_service import (
    MIGRATE_COMMAND,
    SchemaNotCurrentError,
    SchemaRevisionCoreService,
)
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
