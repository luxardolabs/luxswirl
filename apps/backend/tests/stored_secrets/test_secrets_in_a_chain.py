"""Checks that depend on one another and use secrets, imported in one file: each entry is
judged for its own secret, and a parent refused costs its child the link alone."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.check_model import Check
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import DATABASE, LOGIN, VALUE, caller, holder, make_secret

pytestmark = pytest.mark.integration

SITE = "https://api.example.test"


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


def _entry(name: str, parent: str | None, **fields: Any) -> dict[str, Any]:
    return {"display_name": name, "depends_on": parent, **fields}


def _api(name: str, parent: str | None, secret: str) -> dict[str, Any]:
    return _entry(
        name,
        parent,
        check_type="http",
        target=SITE,
        headers={"X-Token": f"{{{{secret:{secret}}}}}"},
    )


async def test_a_chain_of_checks_with_secrets_is_imported_and_exported(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, origins=[DATABASE, SITE])
    entries = [
        # The child first: links are made once every entry is.
        _api("service", "api", "db"),
        _api("api", "database", "db"),
        _entry(
            "database",
            None,
            check_type="postgres",
            target=DATABASE,
            connection_string=LOGIN,
        ),
    ]
    made = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, entries, False, actor_is_admin=True
    )
    assert (made["created"], made["errors"]) == (3, []), made

    document = await CheckTransferCoreService.export_document(db, agent.id)
    exported = document.model_dump(mode="json", exclude_unset=True)["checks"]
    assert VALUE not in document.model_dump_json()
    assert {each["display_name"]: each["depends_on"] for each in exported} == {
        "service": "api",
        "api": "database",
        "database": None,
    }
    again = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, exported, True, actor_is_admin=True
    )
    assert again["errors"] == [], again

    # A parent that names no secret there is fails alone, and nothing of it is kept.
    broken = await CheckTransferCoreService.bulk_import_checks(
        db,
        agent.id,
        [_api("lost", None, "missing"), _api("under-lost", "lost", "db")],
        False,
        actor_is_admin=True,
    )
    assert any("no secret named missing" in str(e) for e in broken["errors"]), broken
    names = set(
        await db.scalars(select(Check.display_name).where(Check.agent_id == agent.id))
    )
    assert "lost" not in names
