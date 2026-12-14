"""An agent's export carries every setting of each check, and an import takes
it back as it was: a check placed by selector (replicate or distribute) keeps
its placement, one that runs at its agent's interval keeps none of its own,
and an active agent's name is set or changed through the admin API, never
cleared.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.check_model import Check
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _as(db: AsyncSession, role: str) -> dict[str, str]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def _agent(db: AsyncSession, **fields: object) -> UUID:
    agent = make_agent(**fields)
    db.add(agent)
    await db.flush()
    return agent.id


async def _round_trip(
    db: AsyncSession, client: AsyncClient, source: UUID, dest: UUID
) -> Check:
    """Export `source`'s one check over the admin API, remove it, import it onto
    `dest`, and return the check the import made. The original goes first, as
    in a move to another server: a copy of a placed check beside it would run
    on the same agents under its name, type and target, and is refused."""
    resp = await client.get(
        f"/api/v1/admin/agents/{source}/checks/export",
        headers=await _as(db, "admin"),
    )
    assert resp.status_code == 200, resp.text
    entries = api_body(resp)["checks"]
    assert len(entries) == 1, entries
    await db.execute(delete(Check).where(Check.agent_id == source))
    result = await CheckTransferCoreService.bulk_import_checks(
        db, dest, entries, overwrite=False, actor_is_admin=True
    )
    assert result["created"] == 1, result
    made = await db.scalar(select(Check).where(Check.agent_id == dest))
    assert made is not None
    return made


async def test_control_a_manual_check_round_trips_its_settings(
    db: AsyncSession, client: AsyncClient
) -> None:
    """Control: a manual check's target and retries survive export + import."""
    source = await _agent(db)
    dest = await _agent(db)
    db.add(
        make_check(
            agent_id=source,
            display_name="web",
            check_type="http",
            target="https://x.test/health",
            retry_attempts=4,
        )
    )
    await db.flush()

    made = await _round_trip(db, client, source, dest)

    assert (made.target, made.retry_attempts, made.assignment_mode) == (
        "https://x.test/health",
        4,
        "manual",
    )


async def test_a_replicated_check_keeps_its_placement_through_export_and_import(
    db: AsyncSession, client: AsyncClient
) -> None:
    """A check replicated to every agent tagged `prod` is exported, then
    imported: it must still be replicated by that selector, not turned into a
    manual check that runs on the one agent it was imported onto."""
    tag = f"prod-{uuid4().hex[:6]}"
    source = await _agent(db, tags=[tag])
    dest = await _agent(db)
    selector = {"tags": [tag]}
    db.add(
        make_check(
            agent_id=source,
            display_name="fleet-web",
            check_type="http",
            target="https://x.test/health",
            assignment_mode="replicate",
            agent_selector=selector,
        )
    )
    await db.flush()

    made = await _round_trip(db, client, source, dest)

    assert (made.assignment_mode, made.agent_selector) == ("replicate", selector), (
        "the export dropped the check's placement: it came back as "
        f"{made.assignment_mode!r} with selector {made.agent_selector!r}"
    )


async def test_a_check_on_the_agent_s_own_interval_keeps_it_through_export_and_import(
    db: AsyncSession, client: AsyncClient
) -> None:
    """A check with no interval of its own runs at its agent's: the round trip
    must not pin it to 60 seconds."""
    source = await _agent(db)
    dest = await _agent(db)
    db.add(
        make_check(
            agent_id=source,
            display_name="own-interval",
            check_type="http",
            target="https://x.test/health",
            interval_seconds=None,
        )
    )
    await db.flush()

    made = await _round_trip(db, client, source, dest)

    assert made.interval_seconds is None, (
        f"the round trip pinned the interval to {made.interval_seconds}"
    )


async def test_an_editor_cannot_erase_an_active_agent_s_name(
    db: AsyncSession, client: AsyncClient
) -> None:
    """An approved agent has a name; PATCH with `agent_name: null` must be
    refused, not store an active agent with no name."""
    agent_id = await _agent(db)
    resp = await client.patch(
        f"/api/v1/admin/agents/{agent_id}",
        json={"agent_name": None},
        headers=await _as(db, "editor"),
    )
    assert resp.status_code == 422, (resp.status_code, resp.text)
