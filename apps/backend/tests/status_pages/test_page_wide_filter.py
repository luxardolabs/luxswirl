"""A status page's own filter: every dynamic group of the page shows only the checks that
match it too, over the web editor, the admin API and MCP. What is listed by hand is shown
whatever it says, and a filter that can match nothing shows nothing, never everything."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.status_page_model import StatusPage
from app.services.views.status_pages_view_service import public_renders
from fixtures.check_runs import api
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from fixtures.heartbeats import bearer
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PAGES = "/api/v1/admin/status-pages"
EVERYTHING: dict[str, Any] = {"type": "group", "name": "All", "filter": {}}


class Sites:
    """Two sites, each an agent with a web and a database check."""

    def __init__(self, home: Agent, store: Agent, checks: dict[str, Check]) -> None:
        self.home = home
        self.store = store
        self.checks = checks


@pytest_asyncio.fixture
async def sites(db: AsyncSession) -> Sites:
    home = make_agent(agent_name="home", tags=["house"])
    store = make_agent(agent_name="store", tags=["shop"])
    db.add_all([home, store])
    await db.flush()
    checks = {
        f"{agent.agent_name}-{kind}": make_check(
            agent_id=agent.id, display_name=f"{agent.agent_name}-{kind}", tags=[kind]
        )
        for agent in (home, store)
        for kind in ("web", "database")
    }
    db.add_all(checks.values())
    await db.flush()
    return Sites(home, store, checks)


@pytest_asyncio.fixture
async def http(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    async with api() as client:
        client.headers.update(await bearer(db, "editor"))
        yield client


async def _make(http: AsyncClient, **body: Any) -> dict[str, Any]:
    answer = await http.post(
        PAGES,
        json={
            "name": "Page",
            "slug": f"p-{uuid4().hex[:8]}",
            "is_public": True,
            **body,
        },
    )
    assert answer.status_code == 201, answer.text
    return dict(api_body(answer))


async def _shown(db: AsyncSession, page: dict[str, Any]) -> set[str]:
    """The checks an anonymous visitor sees."""
    async with api() as visitor:
        answer = await visitor.get(f"/status/{page['slug']}")
    assert answer.status_code == 200
    return set(re.findall(r"\b(?:home|store)-(?:web|database)\b", answer.text))


async def test_every_filter_group_takes_the_pages_filter_on(
    db: AsyncSession, http: AsyncClient, sites: Sites
) -> None:
    page = await _make(
        http,
        filter={"agent_id": str(sites.home.id)},
        items=[
            EVERYTHING,
            {"type": "group", "name": "Web", "filter": {"tags": ["web"]}},
            {
                "type": "group",
                "name": "Of the store",
                "filter": {"agent_id": str(sites.store.id)},
            },
        ],
    )
    assert page["filter"] == {"agent_id": str(sites.home.id), "tags": []}
    assert await _shown(db, page) == {"home-web", "home-database"}


async def test_the_pages_tags_narrow_a_groups_own_tags(
    db: AsyncSession, http: AsyncClient, sites: Sites
) -> None:
    """A group's second tag adds checks; the page's only takes away. An agent's tags
    count, as they do for a group."""
    group = {"type": "group", "name": "Both", "filter": {"tags": ["web", "database"]}}
    by_agents_tag = await _make(http, filter={"tags": ["shop"]}, items=[group])
    by_checks_tag = await _make(
        http, filter={"tags": ["web"], "agent_id": str(sites.store.id)}, items=[group]
    )
    assert await _shown(db, by_agents_tag) == {"store-web", "store-database"}
    assert await _shown(db, by_checks_tag) == {"store-web"}


async def test_what_is_listed_by_hand_is_not_filtered(
    db: AsyncSession, http: AsyncClient, sites: Sites
) -> None:
    page = await _make(
        http,
        filter={"agent_id": str(sites.home.id)},
        items=[
            {"type": "check", "check_id": str(sites.checks["store-web"].id)},
            {
                "type": "group",
                "name": "Listed",
                "checks": [str(sites.checks["store-database"].id)],
            },
        ],
    )
    assert await _shown(db, page) == {"store-web", "store-database"}


async def test_a_page_without_one_shows_what_it_showed(
    db: AsyncSession, http: AsyncClient, sites: Sites
) -> None:
    page = await _make(http, items=[EVERYTHING])
    assert page["filter"] is None
    stored = StatusPage(
        name="Old", slug="old", is_public=True, config=None, items=[dict(EVERYTHING)]
    )
    db.add(stored)
    await db.flush()
    assert await _shown(db, page) == set(sites.checks)
    assert await _shown(db, {"slug": "old"}) == set(sites.checks)


@pytest.mark.parametrize(
    "stored",
    [
        {"agent_id": str(uuid4())},
        {"agent_id": "not an id"},
        {"agents": ["home"]},
        "home",
        [],
    ],
)
async def test_a_filter_that_can_match_nothing_never_shows_everything(
    db: AsyncSession, http: AsyncClient, sites: Sites, stored: Any
) -> None:
    """An agent deleted since, or a filter no rule reads (a later release's)."""
    page = StatusPage(
        name="Gone",
        slug="gone",
        is_public=True,
        config={"filter": stored},
        items=[dict(EVERYTHING)],
    )
    db.add(page)
    await db.flush()
    assert await _shown(db, {"slug": "gone"}) == set()
    async with web_client_as(db, "editor") as editor:
        for path in ("manage", "edit-form"):
            answer = await editor.get(f"/status-pages/{page.id}/{path}")
            assert answer.status_code == 200, answer.text[:300]
    read = await http.get(f"{PAGES}/{page.id}")
    assert read.status_code == 200
    assert api_body(read)["filter"] is not None


async def test_it_is_changed_and_cleared_and_shows_at_once(
    db: AsyncSession, http: AsyncClient, sites: Sites
) -> None:
    public_renders.clear()
    page = await _make(http, items=[EVERYTHING], status_bar_minutes=60)
    url = f"{PAGES}/{page['id']}"
    assert await _shown(db, page) == set(sites.checks)
    held = api_body(
        await http.patch(url, json={"filter": {"agent_id": str(sites.store.id)}})
    )
    narrowed = await _shown(db, page)
    minutes = api_body(await http.patch(url, json={"status_bar_minutes": 120}))
    # One the form would not show, so nobody could clear it there.
    blank = await http.patch(url, json={"filter": {"tags": [" "]}})
    unknown = await http.patch(url, json={"filter": {"agent_id": str(uuid4())}})
    search = await http.patch(url, json={"filter": {"search": "x"}})
    # The form sends tags joined by commas: one in a tag would come back as two tags,
    # which show more.
    comma = await http.patch(url, json={"filter": {"tags": ["eu, web"]}})
    cleared = api_body(await http.patch(url, json={"filter": None}))
    assert held["status_bar_minutes"] == 60
    assert narrowed == {"store-web", "store-database"}
    assert minutes["filter"] == held["filter"]
    assert unknown.status_code == search.status_code == comma.status_code == 422
    assert blank.status_code == 422
    assert cleared["filter"] is None
    assert cleared["status_bar_minutes"] == 120
    assert await _shown(db, page) == set(sites.checks)
    empty = api_body(await http.patch(url, json={"filter": {}}))
    assert empty["filter"] is None


async def _post(db: AsyncSession, page: StatusPage, **over: Any) -> int:
    fields = {
        "name": page.name,
        "slug": page.slug,
        "is_public": "true",
        "status_bar_minutes": "30",
        **over,
    }
    async with web_client_as(db, "editor") as editor:
        answer = await editor.post(f"/status-pages/{page.id}/update", data=fields)
    await db.refresh(page)
    return answer.status_code


async def test_the_editors_form_sets_it_and_a_stale_one_never_widens_the_page(
    db: AsyncSession, http: AsyncClient, sites: Sites
) -> None:
    async with web_client_as(db, "editor") as editor:
        made = await editor.post(
            "/status-pages/create",
            data={
                "name": "Site",
                "slug": "site",
                "is_public": "true",
                "filter_agent_id": str(sites.home.id),
                "filter_tags": "web, shop",
            },
        )
        assert made.status_code == 200, made.text[:300]
        listed = api_body(await http.get(PAGES))["items"]
        (page_id,) = [each["id"] for each in listed if each["slug"] == "site"]
        page = await db.get(StatusPage, UUID(page_id))
        assert page is not None
        form = (await editor.get(f"/status-pages/{page_id}/edit-form")).text
        manage = (await editor.get(f"/status-pages/{page_id}/manage")).text
    drawn = f"{sites.home.id}|web, shop"
    assert f'name="filter_drawn" value="{drawn}"' in form
    assert f'<option value="{sites.home.id}" selected' in form
    assert "Dynamic groups show only checks of the agent home" in manage
    held = {"agent_id": str(sites.home.id), "tags": ["web", "shop"]}
    assert (page.config or {})["filter"] == held

    # A form drawn before the filter was set, or by the release before.
    assert await _post(db, page) == 200
    assert (
        await _post(db, page, filter_agent_id="", filter_tags="", filter_drawn="|")
        == 200
    )
    assert (page.config or {})["filter"] == held

    # Nor does one that sets a tag drop the agent it never showed.
    tagged = {"filter_agent_id": "", "filter_tags": "web", "filter_drawn": "|"}
    assert await _post(db, page, **tagged) == 200
    assert (page.config or {})["filter"] == {**held, "tags": ["web"]}
    page.config = {**(page.config or {}), "filter": held}
    await db.flush()

    edited = {"filter_agent_id": str(sites.home.id), "filter_tags": ""}
    assert await _post(db, page, **edited, filter_drawn=drawn) == 200
    assert (page.config or {})["filter"] == {"agent_id": str(sites.home.id), "tags": []}
    everything = {"filter_agent_id": "", "filter_tags": ""}
    assert await _post(db, page, **everything, filter_drawn=f"{sites.home.id}|") == 200
    assert "filter" not in (page.config or {})


async def test_a_page_of_a_deleted_agent_still_saves(
    db: AsyncSession, sites: Sites
) -> None:
    gone = str(uuid4())
    page = StatusPage(
        name="Gone",
        slug="gone",
        is_public=True,
        config={"filter": {"agent_id": gone, "tags": []}},
        items=[dict(EVERYTHING)],
    )
    db.add(page)
    await db.flush()
    async with web_client_as(db, "editor") as editor:
        form = (await editor.get(f"/status-pages/{page.id}/edit-form")).text
    assert f'<option value="{gone}" selected' in form
    sent = {"filter_agent_id": gone, "filter_tags": "", "filter_drawn": f"{gone}|"}
    assert await _post(db, page, **sent, name="Renamed") == 200
    assert page.name == "Renamed"
    assert (page.config or {})["filter"]["agent_id"] == gone
    assert await _post(db, page, **{**sent, "filter_tags": "web"}) == 200
    assert (page.config or {})["filter"] == {"agent_id": gone, "tags": ["web"]}


async def test_an_assistant_sets_it(db: AsyncSession, sites: Sites) -> None:
    _, token = await user_with_token(db, "editor", ["*"])
    async with mcp_http() as http:
        editor = McpCaller(http, token)
        page = await editor.ok(
            "create_status_page",
            name="Home",
            slug="home",
            is_public=True,
            filter={"agent_id": str(sites.home.id)},
            items=[EVERYTHING],
        )
        shown = await _shown(db, page)
        changed = await editor.ok(
            "update_status_page",
            status_page_id=page["id"],
            changes={"filter": {"tags": ["web"]}},
        )
    assert shown == {"home-web", "home-database"}
    assert changed["filter"] == {"agent_id": None, "tags": ["web"]}
    assert await _shown(db, page) == {"home-web", "store-web"}


async def test_a_form_that_leaves_the_filter_alone_keeps_its_tags_as_stored(
    db: AsyncSession, sites: Sites
) -> None:
    """The API takes a tag with a space at its end, and a check may have that one: a
    save of the page's name does not come to show the checks of another tag."""
    held = {"agent_id": None, "tags": ["web "]}
    page = StatusPage(
        name="Spaced",
        slug="spaced",
        is_public=True,
        config={"filter": held},
        items=[dict(EVERYTHING)],
    )
    db.add(page)
    await db.flush()
    left = {"filter_agent_id": "", "filter_tags": "web ", "filter_drawn": "|web "}
    assert await _post(db, page, **left, name="Renamed") == 200
    assert (page.config or {})["filter"] == held

    home = {**left, "filter_agent_id": str(sites.home.id)}
    assert await _post(db, page, **home) == 200
    assert (page.config or {})["filter"] == {**held, "agent_id": str(sites.home.id)}
