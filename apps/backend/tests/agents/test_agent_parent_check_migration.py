"""Migration 051 adds an agent's parent check, and takes it away again.

The suite's schema is already at head, so this runs the revision itself, down and up
again, and reads what the database holds after each step.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from agents.test_agent_clock_behind_migration import _column
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.agent_model import Agent
from fixtures.factories import make_agent, make_check
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parent.parent.parent
    / "alembic"
    / "versions"
    / "051_agent_parent_check.py"
)


def _run(connection: Any, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev051", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, step)()


async def test_the_column_goes_and_comes_back(db: AsyncSession) -> None:
    home, site = make_agent(), make_agent()
    db.add_all([home, site])
    await db.flush()
    link = make_check(agent_id=home.id)
    db.add(link)
    await db.flush()
    site.depends_on_check_id = link.id
    await db.flush()

    # A server gone back a release: the agents stay, and depend on nothing after it.
    await db.run_sync(lambda s: _run(s.connection(), "downgrade"))
    assert await _column(db, "agents", "depends_on_check_id") is None
    await db.run_sync(lambda s: _run(s.connection(), "upgrade"))
    assert await _column(db, "agents", "depends_on_check_id") == (
        "uuid",
        False,
        Agent.__table__.c.depends_on_check_id.comment,
    )

    ids = {"site": site.id, "link": link.id}
    kept = "SELECT depends_on_check_id FROM agents WHERE id = :site"
    assert (await db.execute(text(kept), {"site": site.id})).one() == (None,)
    await db.execute(
        text("UPDATE agents SET depends_on_check_id = :link WHERE id = :site"), ids
    )
    await db.execute(text("DELETE FROM checks WHERE id = :link"), ids)
    left = await db.scalar(
        text("SELECT count(*) FROM agents WHERE depends_on_check_id IS NOT NULL")
    )
    assert left == 0
