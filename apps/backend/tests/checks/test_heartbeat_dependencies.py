"""What a heartbeat depends on: set, changed and cleared by the admin API, MCP and the
form, refused where it does not fit, and moved up when the check is deleted."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.exceptions import CheckBusyException
from app.core.rate_limit import limiter
from app.crud.check_crud import CheckCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.main import app
from app.models.check_model import Check
from app.schemas.heartbeat_schema import HeartbeatCreate, HeartbeatUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.services.core.parent_suggestion_core_service import (
    ParentSuggestionCoreService,
)
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from fixtures.heartbeats import ADMIN, DAY, bearer, make_heartbeat
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

FORM = {
    "display_name": "nightly",
    "period": "1",
    "period_unit": "days",
    "grace": "1",
    "grace_unit": "hours",
    "enabled": "true",
}


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    limiter.reset()
    yield
    limiter.reset()


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c


async def _chain(db: AsyncSession, length: int) -> list[Check]:
    """Checks of one agent, each under the one before."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    made: list[Check] = []
    for place in range(length):
        check = make_check(
            agent_id=agent.id,
            display_name=f"c{place}",
            target=f"192.0.2.{place + 1}",
            depends_on_check_id=made[-1].id if made else None,
        )
        db.add(check)
        await db.flush()
        made.append(check)
    return made


async def _parent_of(db: AsyncSession, check_id: UUID) -> UUID | None:
    check = await CheckCRUD.get_as_stored(db, check_id)
    assert check is not None
    return check.depends_on_check_id


async def test_the_admin_api_sets_changes_and_clears_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await bearer(db, "editor")
    first, second = await _chain(db, 2)
    resp = await client.post(
        f"{ADMIN}/heartbeats",
        json={
            "display_name": "nightly",
            "period_seconds": DAY,
            "depends_on_check_id": str(first.id),
        },
        headers=editor,
    )
    assert resp.status_code == 201, resp.text
    made = api_body(resp)
    assert made["depends_on_check_id"] == str(first.id)

    one = f"{ADMIN}/heartbeats/{made['id']}"
    for body, parent in (
        ({"depends_on_check_id": str(second.id), "period_seconds": 3_600}, second.id),
        ({"description": "left out, it stays"}, second.id),
        ({"depends_on_check_id": None}, None),
    ):
        resp = await client.patch(one, json=body, headers=editor)
        assert resp.status_code == 200, resp.text
        assert api_body(resp)["depends_on_check_id"] == (parent and str(parent))


async def test_a_parent_that_does_not_fit_is_refused(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await bearer(db, "editor")
    chain = await _chain(db, 8)
    other, _ = await make_heartbeat(db, display_name="other")
    mine, _ = await make_heartbeat(db)

    for parent, why in (
        (uuid4(), "not found"),
        (other, "No check can depend on a heartbeat"),
        (mine, "No check can depend on a heartbeat"),
        (chain[7].id, "at most 8 checks"),
    ):
        resp = await client.patch(
            f"{ADMIN}/heartbeats/{mine}",
            json={"depends_on_check_id": str(parent)},
            headers=editor,
        )
        assert (resp.status_code, why in resp.text) == (422, True), resp.text
        with pytest.raises(Exception, match=why):
            await HeartbeatCoreService.create(
                db,
                HeartbeatCreate(
                    display_name=f"new {parent}",
                    period_seconds=DAY,
                    depends_on_check_id=parent,
                ),
            )
    # The last that fits is taken.
    resp = await client.patch(
        f"{ADMIN}/heartbeats/{mine}",
        json={"depends_on_check_id": str(chain[6].id)},
        headers=editor,
    )
    assert resp.status_code == 200, resp.text


async def test_no_check_depends_on_it_by_any_path(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await bearer(db, "editor")
    (plain,) = await _chain(db, 1)
    beat, _ = await make_heartbeat(db)

    for path, body in (
        (f"checks/{plain.id}", {"depends_on_check_id": str(beat)}),
        (f"agents/{plain.agent_id}", {"depends_on_check_id": str(beat)}),
    ):
        resp = await client.patch(f"{ADMIN}/{path}", json=body, headers=editor)
        assert resp.status_code == 422, resp.text
    resp = await client.put(
        f"{ADMIN}/checks/{plain.id}/dependents",
        json={"dependent_ids": [str(beat)]},
        headers=editor,
    )
    assert resp.status_code == 422
    assert "set on the heartbeat itself" in resp.text


async def test_the_dependents_of_a_check_leave_its_heartbeats_as_they_are(
    db: AsyncSession, client: AsyncClient
) -> None:
    host, below = await _chain(db, 2)
    beat, _ = await make_heartbeat(db, depends_on_check_id=host.id)
    editor = await bearer(db, "editor")
    dependents = f"{ADMIN}/checks/{host.id}/dependents"

    listed = await client.get(dependents, headers=editor)
    assert listed.status_code == 200, listed.text
    assert [each["id"] for each in api_body(listed)] == [str(below.id)]
    resp = await client.put(dependents, json={"dependent_ids": []}, headers=editor)
    assert api_body(resp) == {"added": 0, "removed": 1}

    async with web_client_as(db, "editor") as web:
        panel = await web.get(f"/checks/{host.id}/dependents")
        assert "each set in its own form: nightly" in panel.text
        saved = await web.post(
            f"/checks/{host.id}/dependents", data={"dependent_ids": [str(below.id)]}
        )
        assert saved.status_code in (200, 204), saved.text
    assert await _parent_of(db, below.id) == host.id
    assert await _parent_of(db, beat) == host.id


async def test_the_form_shows_the_parent_and_saves_it(db: AsyncSession) -> None:
    host, below = await _chain(db, 2)
    beat, _ = await make_heartbeat(db, depends_on_check_id=host.id)
    async with web_client_as(db, "editor") as web:
        assert f'value="{below.id}"' in (await web.get("/heartbeats/new")).text
        form = (await web.get(f"/heartbeats/{beat}/edit")).text
        assert f'value="{host.id}" selected' in form
        for parent in (below.id, None):
            saved = await web.post(
                f"/heartbeats/{beat}",
                data=FORM | {"depends_on_check_id": str(parent or "")},
            )
            assert saved.status_code == 200, saved.text
            assert await _parent_of(db, beat) == parent
        made = await web.post(
            "/heartbeats",
            data=FORM | {"display_name": "two", "depends_on_check_id": str(host.id)},
        )
        assert made.status_code == 200, made.text
        page = (await web.get(f"/check/{host.id}")).text
    assert "2 dependents" in page


async def test_the_mcp_tools_set_it(db: AsyncSession) -> None:
    host, below = await _chain(db, 2)
    _, token = await user_with_token(db, "editor", ["*"])
    async with mcp_http() as http:
        caller = McpCaller(http, token)
        made = await caller.ok(
            "create_heartbeat",
            display_name="nightly",
            period_seconds=DAY,
            depends_on_check_id=str(host.id),
        )
        assert made["depends_on_check_id"] == str(host.id)
        changed = await caller.ok(
            "update_heartbeat",
            check_id=made["id"],
            changes={"depends_on_check_id": str(below.id)},
        )
    assert changed["depends_on_check_id"] == str(below.id)


@pytest.mark.parametrize("how", ["single", "bulk", "agent"])
async def test_a_delete_of_the_parent_moves_it_up(db: AsyncSession, how: str) -> None:
    (above,) = await _chain(db, 1)
    (host,) = await _chain(db, 1)
    host.depends_on_check_id = above.id
    await db.flush()
    beat, _ = await make_heartbeat(db, depends_on_check_id=host.id)
    told = await CheckDependencyCoreService.told_delete(
        db, check_ids=[host.id], actor_is_admin=False
    )
    assert told == "Dependents that move up: 1 to 'c0'."

    if how == "single":
        await CheckCoreService.delete_check(db, host.id)
    elif how == "bulk":
        await CheckCoreService.bulk_delete(db, [host.id], actor_is_admin=False)
    else:
        await AgentCoreService.delete_agent(db, host.agent_id, actor_is_admin=False)

    assert await _parent_of(db, beat) == above.id


async def test_a_suggested_parent_counts_the_heartbeats_of_a_chain(
    db: AsyncSession,
) -> None:
    """Seven checks and a heartbeat are a whole chain: no ping goes above it."""
    chain = await _chain(db, 7)
    chain[0].check_type, chain[0].target = "tcp", "192.0.2.200"
    chain[0].check_config = {"port": 22}
    ping = make_check(
        agent_id=chain[0].agent_id, display_name="ping", target="192.0.2.200"
    )
    db.add(ping)
    await db.flush()
    before = await ParentSuggestionCoreService.suggest(db)
    assert [each.parent_id for each in before.suggestions] == [ping.id]

    await make_heartbeat(db, depends_on_check_id=chain[6].id)

    after = await ParentSuggestionCoreService.suggest(db)
    assert after.suggestions == []
    assert [each.check_id for each in after.not_possible] == [chain[0].id]


async def test_a_new_parent_is_waited_for_as_a_delete_of_it_is(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dependency lock on the parent comes before any row; a save that sends the
    parent it has takes none."""
    host, other = await _chain(db, 2)
    beat, _ = await make_heartbeat(db, depends_on_check_id=host.id)
    calls: list[set[UUID]] = []

    async def busy(_db: Any, check_ids: Any, **_: Any) -> bool:
        calls.append(set(check_ids))
        return False

    monkeypatch.setattr(CheckDependencyCRUD, "hold_dependency", busy)
    await HeartbeatCoreService.update(
        db, beat, HeartbeatUpdate(depends_on_check_id=host.id)
    )
    assert calls == []
    with pytest.raises(CheckBusyException):
        await HeartbeatCoreService.update(
            db, beat, HeartbeatUpdate(depends_on_check_id=other.id)
        )
    with pytest.raises(CheckBusyException):
        await HeartbeatCoreService.create(
            db,
            HeartbeatCreate(
                display_name="new",
                period_seconds=DAY,
                depends_on_check_id=other.id,
            ),
        )
    assert calls == [{beat, other.id}, {other.id}]
