"""What the pages of a status page's editor draw for static/js/dashboard-manage.js and for
the routes they post to: each item's hooks, the fields of a group's filter, the order its
next click asks for, the filters of the available checks, and the settings form's fields."""

from __future__ import annotations

import re
from html import unescape
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.status_page_model import StatusPage
from fixtures.factories import make_agent, make_check
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_ATTR = re.compile(r'([\w:@-]+)="([^"]*)"')


def _tags(html: str, element: str, holding: str) -> list[dict[str, str]]:
    """The attributes of each `element` whose own tag holds `holding`."""
    return [
        {name: unescape(value) for name, value in _ATTR.findall(attrs)}
        for attrs in re.findall(rf"<{element}\b([^>]*)>", html)
        if holding in attrs
    ]


@pytest_asyncio.fixture
async def agent(db: AsyncSession) -> Agent:
    agent = make_agent(agent_name="edge-1", tags=["edge"])
    db.add(agent)
    await db.flush()
    return agent


@pytest_asyncio.fixture
async def check(db: AsyncSession, agent: Agent) -> Check:
    check = make_check(agent_id=agent.id, display_name="Web shop", tags=["shop"])
    db.add(check)
    await db.flush()
    return check


async def _manage(db: AsyncSession, *items: dict[str, Any], **page: Any) -> str:
    stored = StatusPage(
        **{
            "name": "Shop",
            "slug": f"p-{uuid4().hex[:8]}",
            "is_public": True,
            "items": list(items),
            **page,
        }
    )
    db.add(stored)
    await db.flush()
    async with web_client_as(db, "editor") as editor:
        answer = await editor.get(f"/status-pages/{stored.id}/manage")
    assert answer.status_code == 200, answer.text[:300]
    return answer.text


async def test_a_dynamic_groups_filter_is_drawn_field_by_field(
    db: AsyncSession, agent: Agent, check: Check
) -> None:
    drawn = await _manage(
        db,
        {"type": "check", "check_id": str(check.id)},
        {
            "type": "group",
            "name": "Shop",
            "filter": {
                "agent_id": str(agent.id),
                "check_type": check.check_type,
                "tags": ["shop", "web"],
                "exclude_tags": ["dev"],
                "search": "Web",
            },
        },
    )

    fields = _tags(drawn, "(?:input|select)", "data-group-filter=")
    assert [field["data-group-filter"] for field in fields] == [
        "agent",
        "type",
        "tags",
        "exclude-tags",
        "search",
    ]
    # The group's place on the page, by which its edits are addressed.
    assert {field["data-item-index"] for field in fields} == {"1"}
    assert [field.get("value") for field in fields[2:]] == ["shop, web", "dev", "Web"]
    assert f'<option value="{agent.id}" selected>edge-1</option>' in drawn
    assert f'<option value="{check.check_type}" selected>' in drawn
    for field in fields:
        assert f'<label for="{field["id"]}"' in drawn


@pytest.mark.parametrize(
    ("by", "direction", "title", "following"),
    [
        ("name", "asc", "Sort by Name (Z-A)", "desc"),
        ("name", "desc", "Sort by Name (A-Z)", "asc"),
        ("status", "asc", "Sort by Status (Down First)", "desc"),
        ("status", "desc", "Sort by Status (Up First)", "asc"),
        ("latency", "asc", "Sort by Latency (Slow First)", "desc"),
        ("latency", "desc", "Sort by Latency (Fast First)", "asc"),
        ("uptime", "desc", "Sort by Uptime (Low First)", "asc"),
        ("uptime", "asc", "Sort by Uptime (High First)", "desc"),
        ("manual", "asc", "Manual Order", "asc"),
    ],
)
async def test_a_sort_button_says_and_asks_for_what_comes_next(
    db: AsyncSession, by: str, direction: str, title: str, following: str
) -> None:
    drawn = await _manage(
        db,
        {
            "type": "group",
            "name": "Core",
            "checks": [],
            "sort_by": by,
            "sort_direction": direction,
        },
    )

    buttons = _tags(drawn, "button", "data-group-sort")
    assert [button["data-sort-by"] for button in buttons] == [
        "manual",
        "name",
        "status",
        "latency",
        "uptime",
    ]
    (pressed,) = [button for button in buttons if button["aria-pressed"] == "true"]
    assert pressed["data-sort-by"] == by
    assert pressed["title"] == title
    assert pressed["data-sort-direction"] == following
    assert pressed["data-group-index"] == "0"


async def test_an_item_is_deleted_by_the_list_and_on_the_page_it_was_drawn_from(
    db: AsyncSession, check: Check
) -> None:
    drawn = await _manage(db, {"type": "check", "check_id": str(check.id)})

    (delete,) = _tags(drawn, "button", 'data-ajax-method="DELETE"')
    assert delete["data-ajax-url"].endswith("/remove-item/0")
    assert delete["data-ajax-source"] == delete["data-ajax-target"]
    assert delete["data-ajax-target"] == "#dashboard-items"
    assert delete["data-page-version-from"] == "#dashboard-page-version"


async def test_a_check_the_page_cannot_describe_is_drawn_by_its_id(
    db: AsyncSession, check: Check
) -> None:
    alone, grouped = str(uuid4()), str(uuid4())
    drawn = await _manage(
        db,
        {"type": "check", "check_id": alone},
        {"type": "group", "name": "Core", "checks": [str(check.id), grouped]},
        {"type": "group", "name": "Empty", "checks": []},
        {"type": "group", "name": "None", "filter": {"search": "no such check"}},
    )

    assert f"Check #{alone}" in drawn
    assert f"Check #{grouped}" in drawn
    assert "Drop checks here" in drawn
    assert "No checks match current filters" in drawn


async def test_every_filter_of_the_available_checks_asks_for_them_with_all(
    db: AsyncSession, check: Check
) -> None:
    """The picked tags sit in a hidden field, which asks when the script changes it."""
    drawn = await _manage(db)

    asking = {
        field["name"]: field
        for field in _tags(drawn, "(?:input|select)", "/available-checks")
    }
    assert set(asking) == {"agent_id", "check_type", "status", "tags", "search"}
    for field in asking.values():
        assert field["hx-target"] == "#available-checks-list"
        assert "hx-include" not in field  # inherited from around them
    (around,) = _tags(drawn, "div", "[name='check_type']")
    assert set(re.findall(r"\[name='(\w+)'\]", around["hx-include"])) == set(asking)
    filters = drawn[
        drawn.index('hx-include="') : drawn.index('id="available-checks-list"')
    ]
    assert all(f'name="{name}"' in filters for name in asking)
    assert asking["tags"]["type"] == "hidden"
    assert asking["tags"]["hx-trigger"] == "change"


@pytest.mark.parametrize("is_public", [True, False])
async def test_the_editor_says_who_may_open_the_page(
    db: AsyncSession, is_public: bool
) -> None:
    drawn = await _manage(
        db, slug="shop-status", is_public=is_public, description="For customers"
    )

    assert ("https://test/status/shop-status" in drawn) is is_public
    assert "For customers" in drawn
    assert "No checks added yet" in drawn


async def test_the_settings_form_posts_the_fields_its_route_takes(
    db: AsyncSession,
) -> None:
    page = StatusPage(
        name="Shop",
        slug="caf\u00e9",  # stored before a slug had to be ASCII
        is_public=False,
        items=[],
        config={"status_bar_minutes": 240},
    )
    db.add(page)
    await db.flush()
    async with web_client_as(db, "editor") as editor:
        new = (await editor.get("/status-pages/create-form")).text
        edit = (await editor.get(f"/status-pages/{page.id}/edit-form")).text

    fields = {
        "name",
        "slug",
        "description",
        "is_public",
        "status_bar_minutes",
        "filter_agent_id",
        "filter_tags",
    }
    controls = "(?:input|select|textarea)"
    assert {field["name"] for field in _tags(new, controls, "name=")} == fields
    drawn = {field["name"]: field for field in _tags(edit, controls, "name=")}
    assert set(drawn) == fields | {"filter_drawn"}
    assert "pattern" not in drawn["slug"]
    assert "pattern" in _tags(new, "input", 'name="slug"')[0]
    assert re.search(r'name="is_public"[^>]* checked', new)
    assert not re.search(r'name="is_public"[^>]* checked', edit)
    assert '<option value="240" selected>' in edit


@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_a_list_with_nothing_in_it_offers_a_page_to_who_may_make_one(
    db: AsyncSession, role: str
) -> None:
    async with web_client_as(db, role) as reader:
        listed = (await reader.get("/status-pages")).text

    assert "No status pages yet" in listed
    offered = listed.count("/status-pages/create-form")
    assert offered == (2 if role == "editor" else 0)
