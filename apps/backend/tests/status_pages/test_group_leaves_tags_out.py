"""A filter group's `exclude_tags`: a check that has one, or whose agent has one, is not
shown, whatever else it matches; on the public page, in the editor and over MCP."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.status_page_model import StatusPage
from app.schemas.admin_status_page_schema import PageFilter
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.status_page_core_service import StatusPageCoreService
from app.services.views._dashboard_render import DashboardRender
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


@pytest.mark.parametrize(
    ("group", "shown"),
    [
        ({"tags": ["web"]}, {"home web", "home dev", "store web"}),
        ({"tags": ["web"], "exclude_tags": ["dev"]}, {"home web", "store web"}),
        ({"tags": ["web"], "exclude_tags": ["dev", "store"]}, {"home web"}),
        ({"exclude_tags": ["web"]}, {"home bare"}),
        ({"tags": ["dev"], "exclude_tags": ["dev"]}, set()),
        ({"search": "home", "exclude_tags": ["dev"]}, {"home web", "home bare"}),
        ({"tags": ["web"], "exclude_tags": []}, {"home web", "home dev", "store web"}),
    ],
)
async def test_what_a_group_shows(
    db: AsyncSession, group: dict[str, Any], shown: set[str]
) -> None:
    await _fleet(db)
    match = await DashboardRender.get_checks_matching_filter(db, group)
    assert {check.display_name for check in match.checks} == shown
    assert match.more == 0


async def test_past_the_cut_the_count_leaves_them_out_too(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fleet(db)
    monkeypatch.setattr("app.services.views._dashboard_render.MAX_GROUP_CHECKS", 1)
    match = await DashboardRender.get_checks_matching_filter(
        db, {"tags": ["web"], "exclude_tags": ["dev"]}
    )
    assert (len(match.checks), match.more) == (1, 1)


@pytest.mark.parametrize("most", [1_000, 1])
async def test_the_whole_pages_filter_holds_beside_it(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, most: int
) -> None:
    """A check must have one of the page's tags, and none that the group leaves out."""
    await _fleet(db)
    monkeypatch.setattr("app.services.views._dashboard_render.MAX_GROUP_CHECKS", most)
    match = await DashboardRender.get_checks_matching_filter(
        db, {"exclude_tags": ["dev"]}, page=PageFilter(tags=["web"])
    )
    names = {check.display_name for check in match.checks}
    assert names <= {"home web", "store web"}
    assert len(names) + match.more == 2


async def _stored(db: AsyncSession) -> list[dict[str, Any]]:
    db.expire_all()
    page = await db.scalar(select(StatusPage))
    assert page is not None
    return page.items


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
