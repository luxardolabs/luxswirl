"""A filter group's `exclude_tags`: a check that has one, or whose agent has one, is not
shown, whatever else it matches; on the public page, in the editor and over MCP."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.status_page_model import StatusPage
from app.schemas.admin_status_page_schema import MAX_GROUP_CHECKS
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.status_page_core_service import StatusPageCoreService
from fixtures.factories import make_agent, make_check, make_user
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _fleet(db: AsyncSession) -> None:
    """Home (no agent tags) and a store (agent tag `store`), each with web checks."""
    home, store = make_agent(tags=None), make_agent(tags=["store"])
    db.add_all([home, store])
    await db.flush()
    db.add_all(
        [
            make_check(agent_id=home.id, display_name="home web", tags=["web"]),
            make_check(agent_id=home.id, display_name="home dev", tags=["web", "dev"]),
            make_check(agent_id=home.id, display_name="home bare", tags=None),
            make_check(agent_id=store.id, display_name="store web", tags=["web"]),
        ]
    )
    await db.flush()


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    """Signed in to the web UI as an editor."""
    limiter.reset()
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c
    limiter.reset()


FLEET = ("home web", "home dev", "home bare", "store web")


async def _drawn(
    db: AsyncSession,
    client: AsyncClient,
    group: dict[str, Any],
    page_tags: list[str] | None = None,
) -> str:
    """A public page of one filter group, with a filter of its own or none, drawn."""
    page = StatusPage(
        name="Drawn",
        slug=f"drawn-{uuid4().hex[:8]}",
        is_public=True,
        items=[{"type": "group", "name": "All", "filter": group}],
        config={"filter": {"tags": page_tags}} if page_tags else None,
    )
    db.add(page)
    await db.flush()
    drawn = await client.get(f"/status/{page.slug}/partial")
    assert drawn.status_code == 200, drawn.text[:300]
    return drawn.text


@pytest.mark.parametrize(
    ("group", "page_tags", "shown"),
    [
        ({"tags": ["web"]}, None, {"home web", "home dev", "store web"}),
        ({"tags": ["web"], "exclude_tags": ["dev"]}, None, {"home web", "store web"}),
        ({"tags": ["web"], "exclude_tags": ["dev", "store"]}, None, {"home web"}),
        ({"exclude_tags": ["web"]}, None, {"home bare"}),
        ({"tags": ["dev"], "exclude_tags": ["dev"]}, None, set()),
        ({"search": "home", "exclude_tags": ["dev"]}, None, {"home web", "home bare"}),
        (
            {"tags": ["web"], "exclude_tags": []},
            None,
            {"home web", "home dev", "store web"},
        ),
        # The whole page's filter holds beside it.
        ({"exclude_tags": ["dev"]}, ["web"], {"home web", "store web"}),
        ({"exclude_tags": ["dev"]}, ["store"], {"store web"}),
    ],
)
async def test_what_a_group_shows(
    db: AsyncSession,
    client: AsyncClient,
    group: dict[str, Any],
    page_tags: list[str] | None,
    shown: set[str],
) -> None:
    await _fleet(db)
    drawn = await _drawn(db, client, group, page_tags)
    assert {name for name in FLEET if name in drawn} == shown


@pytest.mark.parametrize("page_tags", [None, ["web"]])
async def test_past_the_cut_the_count_leaves_them_out_too(
    db: AsyncSession, client: AsyncClient, page_tags: list[str] | None
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    db.add_all(
        make_check(agent_id=agent.id, tags=["web", *more])
        for more in [[]] * (MAX_GROUP_CHECKS + 1) + [["dev"]] * 3
    )
    await db.flush()
    group = {"tags": ["web"], "exclude_tags": ["dev"]}
    drawn = await _drawn(db, client, group, page_tags)
    assert len(re.findall(r'class="status-card ', drawn)) == MAX_GROUP_CHECKS
    assert 'data-more-checks="1"' in drawn


async def _stored(db: AsyncSession) -> list[dict[str, Any]]:
    db.expire_all()
    page = await db.scalar(select(StatusPage))
    assert page is not None
    return page.items


async def test_an_assistant_sets_it_and_a_visitor_sees_none_of_them(
    db: AsyncSession, client: AsyncClient
) -> None:
    await _fleet(db)
    _, token = await make_mcp_token(db, "editor", ["*"])
    group = {
        "type": "group",
        "name": "Web",
        "filter": {"tags": ["web"], "exclude_tags": ["store"]},
    }
    async with mcp_client(token) as mcp:
        page = await mcp.call(
            "create_status_page",
            {"name": "Home", "slug": "home", "is_public": True, "items": [group]},
        )
        read = await mcp.call("get_status_page", {"status_page_id": page["id"]})
    assert read["items"][0]["filter"]["exclude_tags"] == ["store"]

    seen = await client.get("/status/home")
    assert seen.status_code == 200
    assert "home web" in seen.text
    assert "store web" not in seen.text


async def test_the_editor_draws_it_and_saves_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    await _fleet(db)
    page = StatusPage(
        name="Home",
        slug="home",
        items=[{"type": "group", "name": "Web", "filter": {"tags": ["web"]}}],
    )
    db.add(page)
    await db.flush()
    page_id = page.id

    async def save(filter: dict[str, Any]) -> str:
        db.expire_all()
        drawn = (await StatusPageCoreService.get_status_page(db, page_id)).updated_at
        saved = await client.patch(
            f"/status-pages/{page_id}/update-group-filters/0",
            data={"filter_json": json.dumps(filter)},
            headers={"HX-Request": "true", "X-Page-Version": drawn.isoformat()},
        )
        assert saved.status_code == 200, saved.text
        return saved.text

    drawn = await save({"tags": ["web"], "exclude_tags": ["dev"]})
    assert (await _stored(db))[0]["filter"] == {
        "tags": ["web"],
        "exclude_tags": ["dev"],
    }
    assert "home web" in drawn
    assert "home dev" not in drawn
    (field,) = [
        tag for tag in re.findall(r"<input[^>]*>", drawn) if "exclude-tags" in tag
    ]
    assert 'value="dev"' in field

    # A group that leaves nothing out is stored as it always was.
    await save({"tags": ["web"], "exclude_tags": []})
    assert (await _stored(db))[0]["filter"] == {"tags": ["web"]}
