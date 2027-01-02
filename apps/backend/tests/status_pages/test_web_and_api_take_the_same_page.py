"""A status page is held to one set of rules by the web editor, the admin API and
MCP, and a page stored before a rule existed still loads and saves."""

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
from app.models.check_model import Check
from app.models.status_page_model import StatusPage
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_user
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BASE = f"https://{settings.allowed_hosts[0]}"
PAGES = "/api/v1/admin/status-pages"


@pytest_asyncio.fixture
async def editor(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    """An editor signed in to the web, whose API token the client sends too."""
    limiter.reset()
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    _, token = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=["*"])
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=BASE,
        headers={"Origin": BASE, "Authorization": f"Bearer {token}"},
        cookies={settings.security.session_cookie_name: session},
    ) as c:
        yield c
    limiter.reset()


async def _page(db: AsyncSession, **fields: Any) -> StatusPage:
    page = StatusPage(
        **{"name": "Ops", "slug": f"p-{uuid4().hex[:8]}", "items": [], **fields}
    )
    db.add(page)
    await db.flush()
    return page


async def _check(db: AsyncSession, **fields: Any) -> Check:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, **fields)
    db.add(check)
    await db.flush()
    return check


@pytest.mark.parametrize(
    "fields",
    [
        {"slug": "caf\u00e9"},
        {"slug": "\u00b2"},
        {"slug": "\u0441\u0442\u0430\u0442\u0443\u0441"},
        {"name": "Ops\u202egnp.exe"},
        {"name": "Ops\x07"},
        {"description": "a\x1bb"},
    ],
)
async def test_text_the_api_refuses_is_refused_by_the_web(
    editor: AsyncClient, db: AsyncSession, fields: dict[str, str]
) -> None:
    page = await _page(db)
    page_id = page.id
    sent = {"name": "x", "slug": "fresh", **fields}

    api = await editor.post(PAGES, json=sent)
    created = await editor.post("/status-pages/create", data=sent)
    updated = await editor.post(f"/status-pages/{page_id}/update", data=sent)
    plain = await editor.post(
        "/status-pages/create", data={"name": "x", "slug": "fresh"}
    )

    assert api.status_code == 422
    assert created.status_code in (400, 422)
    assert updated.status_code in (400, 422)
    assert plain.status_code == 200


async def test_a_page_stored_before_the_rule_still_loads_and_saves(
    editor: AsyncClient, db: AsyncSession
) -> None:
    slug = f"caf\u00e9-{uuid4().hex[:6]}"
    page = await _page(db, name="Ops\u202e", slug=slug, description="one\ntwo\x1b")
    base = f"/status-pages/{page.id}"

    form = await editor.get(f"{base}/edit-form")
    saved = await editor.post(
        f"{base}/update",
        data={
            "name": "Ops\u202e",
            "slug": slug,
            "description": "one\r\ntwo\x1b",
            "is_public": "true",
            "status_bar_minutes": "60",
        },
    )

    assert form.status_code == 200
    assert "pattern=" not in form.text  # one would stop the browser sending it
    assert saved.status_code == 200, saved.text
    await db.refresh(page)
    assert (page.name, page.slug, page.description) == (
        "Ops\u202e",
        slug,
        "one\ntwo\x1b",
    )
    assert page.is_public
    assert page.config == {"status_bar_minutes": 60}
    assert (await editor.get(f"/status/{slug}")).status_code == 200


async def test_the_form_of_a_page_with_no_description_shows_none(
    db: AsyncSession, editor: AsyncClient
) -> None:
    """The word would be saved back, and the public page prints it."""
    page = await _page(db, description=None)
    form = await editor.get(f"/status-pages/{page.id}/edit-form")
    drawn = re.search(r'<textarea[^>]*name="description"[^>]*>(.*?)</', form.text, re.S)
    # A browser drops the line break right after the tag.
    assert drawn is not None and drawn[1].removeprefix("\n") == ""


async def test_an_edit_clears_a_description(
    editor: AsyncClient, db: AsyncSession
) -> None:
    page = await _page(db, description="old")

    await editor.post(
        f"/status-pages/{page.id}/update",
        data={"name": "New", "slug": page.slug, "description": ""},
    )

    await db.refresh(page)
    assert (page.name, page.description) == ("New", None)


async def test_a_group_filter_names_an_agent_that_exists(
    editor: AsyncClient, db: AsyncSession
) -> None:
    ghost = {"agent_id": str(uuid4())}
    group = {"type": "group", "name": "g", "order": 0}
    page = await _page(db, items=[{**group, "filter": {"tags": ["a"]}}])
    base = f"/status-pages/{page.id}"

    async def refilter(filter: dict[str, Any]) -> int:
        await db.refresh(page)
        answer = await editor.patch(
            f"{base}/update-group-filters/0",
            data={"filter_json": json.dumps(filter)},
            headers={"X-Page-Version": page.updated_at.isoformat()},
        )
        return answer.status_code

    api = await editor.post(
        PAGES,
        json={
            "name": "x",
            "slug": "ghost",
            "items": [{"type": "group", "name": "g", "filter": ghost}],
        },
    )
    added = await editor.post(
        f"{base}/add-group", data={"name": "g", "filter_json": json.dumps(ghost)}
    )

    assert (api.status_code, added.status_code) == (422, 422)
    assert await refilter(ghost) == 422
    assert await refilter({"tags": ["b"]}) == 200

    # One stored naming an agent deleted since is still edited.
    page.items = [{**group, "filter": ghost}]
    await db.flush()
    assert await refilter({**ghost, "tags": ["b"]}) == 200


async def test_a_check_is_a_pages_own_item_once(
    editor: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    item = {"type": "check", "check_id": str(check.id)}
    listed = {"type": "group", "name": "g", "checks": [str(check.id)]}
    page = await _page(db)
    twice = await _page(db, items=[{**item, "order": n} for n in range(2)])

    async def put(page: StatusPage, items: list[dict[str, Any]]) -> int:
        url = f"{PAGES}/{page.id}/items"
        return (await editor.put(url, json={"items": items})).status_code

    created = await editor.post(
        PAGES, json={"name": "x", "slug": "twice", "items": [item, item]}
    )

    assert created.status_code == 422
    assert await put(page, [item, item]) == 422
    assert await put(page, [item, listed, listed]) == 200
    # A page stored with a repeat is written back with it, never with more.
    assert await put(twice, [item, item, listed]) == 200
    assert await put(twice, [item] * 3) == 422


@pytest.mark.parametrize(
    ("method", "path", "field"),
    [
        ("POST", "add-group", "filter_json"),
        ("PATCH", "update-group-filters/0", "filter_json"),
        ("POST", "reorder", "items_json"),
    ],
)
async def test_json_nested_past_the_parser_is_a_client_error(
    editor: AsyncClient, db: AsyncSession, method: str, path: str, field: str
) -> None:
    page = await _page(
        db, items=[{"type": "group", "name": "g", "order": 0, "filter": {}}]
    )
    await db.refresh(page)

    answer = await editor.request(
        method,
        f"/status-pages/{page.id}/{path}",
        data={"name": "g", field: "[" * 200_000},
        headers={"X-Page-Version": page.updated_at.isoformat()},
    )

    assert answer.status_code == 400


async def test_a_groups_tags_match_any_of_them_and_its_tool_says_so(
    editor: AsyncClient, db: AsyncSession
) -> None:
    both = await _check(db, tags=["prod", "public"], display_name="shop-front")
    one = await _check(db, tags=["prod"], display_name="payroll")
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        tools = await mcp.tools()
    page = await _page(
        db,
        is_public=True,
        items=[{"type": "group", "name": "g", "filter": {"tags": ["public", "prod"]}}],
    )

    body = (await editor.get(f"/status/{page.slug}")).text

    assert both.display_name in body
    assert one.display_name in body
    for name in ("create_status_page", "set_status_page_items"):
        said = tools[name]["description"]
        assert "needs any one of those listed" in said
        assert "every tag" not in said
    spec = (await editor.get("/api/v1/admin/openapi.json")).json()
    tags = spec["components"]["schemas"]["GroupFilter"]["properties"]["tags"]
    assert "at least one" in tags["description"]
