"""A status page's anonymous render has a bounded cost.

A page holds at most 500 items, a listed group at most 1000 checks and a page
10,000 named checks. A filter group resolves its checks when the page renders,
one set of statements per group, so a page holds at most 10 filter groups and
each resolves to at most 1000 checks, cut by the query's LIMIT and shown with
the number left out. Every write path refuses a page past a cap with a 422; a
page stored past one still renders, its filter groups past the cap shown as
not resolved, and is written back as it stands or edited down.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.exceptions import ValidationException
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.status_page_model import StatusPage
from app.schemas.admin_status_page_schema import (
    MAX_FILTER_GROUPS,
    MAX_GROUP_CHECKS,
    MAX_PAGE_CHECKS,
)
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.status_page_core_service import StatusPageCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PAGES = "/api/v1/admin/status-pages"
HX = {"HX-Request": "true"}

# The caps under test, written out: the test holds the code to them.
FILTER_GROUPS = 10
GROUP_CHECKS = 1000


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


@pytest_asyncio.fixture
async def anonymous(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


@pytest_asyncio.fixture
async def agent(db: AsyncSession) -> Agent:
    row = make_agent()
    db.add(row)
    await db.flush()
    return row


async def _token(db: AsyncSession) -> dict[str, str]:
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="editor", scopes=["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


def _slug() -> str:
    return f"cap-{uuid4().hex[:8]}"


def _filter_groups(
    n: int, filter: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    return [
        {"type": "group", "name": f"f{i}", "filter": dict(filter or {})}
        for i in range(n)
    ]


async def _stored_page(db: AsyncSession, items: list[dict[str, Any]]) -> StatusPage:
    """A page stored as given, past any cap, as an older build let one grow."""
    page = StatusPage(
        name="big",
        slug=_slug(),
        is_public=True,
        items=[{**item, "order": i} for i, item in enumerate(items)],
    )
    db.add(page)
    await db.flush()
    return page


def _written_back(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [{k: v for k, v in i.items() if k != "order"} for i in body["items"]]


# ---- writes over the filter-group cap are refused, on every path -----------


async def test_the_admin_api_refuses_a_new_page_past_the_filter_group_cap(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _token(db)

    at_cap = await client.post(
        PAGES,
        json={"name": "x", "slug": _slug(), "items": _filter_groups(FILTER_GROUPS)},
        headers=editor,
    )
    past = await client.post(
        PAGES,
        json={
            "name": "x",
            "slug": _slug(),
            "items": _filter_groups(FILTER_GROUPS + 1),
        },
        headers=editor,
    )

    assert at_cap.status_code == 201, at_cap.text[:300]
    assert past.status_code == 422, past.text[:300]
    # A request body's validation names the field, never its message.
    assert api_body(past)["errors"] == [{"loc": "body.items", "type": "value_error"}]


async def test_the_admin_api_refuses_items_past_the_filter_group_cap(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _token(db)
    created = await client.post(
        PAGES, json={"name": "x", "slug": _slug()}, headers=editor
    )
    page_id = api_body(created)["id"]

    past = await client.put(
        f"{PAGES}/{page_id}/items",
        json={"items": _filter_groups(FILTER_GROUPS + 1)},
        headers=editor,
    )

    assert past.status_code == 422, past.text[:300]
    assert f"at most {FILTER_GROUPS} filter groups" in past.text


async def _add_group(
    client: AsyncClient, page_id: UUID, filter_json: str | None
) -> Any:
    data = {"name": "one more"}
    if filter_json is not None:
        data["filter_json"] = filter_json
    return await client.post(
        app.url_path_for("status_page_items.add_group", status_page_id=str(page_id)),
        data=data,
        headers=HX,
    )


def _toast(resp: Any) -> str:
    """The message of the error toast an HTMX refusal carries."""
    return str(json.loads(resp.headers["HX-Trigger"])["showToast"]["message"])


async def test_the_web_editor_refuses_a_filter_group_past_the_cap(
    db: AsyncSession, client: AsyncClient
) -> None:
    page = await _stored_page(db, _filter_groups(FILTER_GROUPS))

    filtered = await _add_group(client, page.id, "{}")
    listed = await _add_group(client, page.id, None)

    assert filtered.status_code == 422, filtered.text[:300]
    assert f"at most {FILTER_GROUPS} filter groups" in _toast(filtered)
    # A group that lists its checks resolves nothing at render: still taken.
    assert listed.status_code == 200, listed.text[:300]


async def test_the_web_editor_refuses_an_item_past_the_item_cap_with_a_422(
    db: AsyncSession, client: AsyncClient
) -> None:
    page = await _stored_page(
        db, [{"type": "check", "check_id": str(uuid4())} for _ in range(500)]
    )

    resp = await _add_group(client, page.id, None)

    assert resp.status_code == 422, resp.text[:300]
    assert "at most 500 items" in _toast(resp)


# ---- a filter group resolves to at most the cap, and says so ---------------


async def test_a_filter_group_past_the_check_cap_renders_within_it_and_says_so(
    db: AsyncSession, anonymous: AsyncClient, agent: Agent
) -> None:
    db.add_all([make_check(agent_id=agent.id) for _ in range(GROUP_CHECKS + 1)])
    await db.flush()
    page = await _stored_page(
        db,
        [{"type": "group", "name": "All", "filter": {"agent_id": str(agent.id)}}],
    )

    resp = await anonymous.get(f"/status/{page.slug}/partial")

    assert resp.status_code == 200, resp.text[:300]
    assert len(re.findall(r'class="status-card ', resp.text)) == GROUP_CHECKS
    assert 'data-more-checks="1"' in resp.text


async def test_the_editor_shows_a_filter_groups_checks_left_out(
    db: AsyncSession, client: AsyncClient, agent: Agent
) -> None:
    db.add_all([make_check(agent_id=agent.id) for _ in range(GROUP_CHECKS + 2)])
    await db.flush()
    page = await _stored_page(
        db,
        [{"type": "group", "name": "All", "filter": {"agent_id": str(agent.id)}}],
    )

    resp = await client.get(
        app.url_path_for("status_page_items.index", status_page_id=str(page.id)),
        headers=HX,
    )

    assert resp.status_code == 200, resp.text[:300]
    assert 'data-more-checks="2"' in resp.text


# ---- a page stored past the cap renders and is edited down -----------------


async def test_a_page_past_the_filter_group_cap_renders_the_first_groups(
    db: AsyncSession, anonymous: AsyncClient, agent: Agent
) -> None:
    db.add(make_check(agent_id=agent.id))
    await db.flush()
    page = await _stored_page(
        db, _filter_groups(FILTER_GROUPS + 2, {"agent_id": str(agent.id)})
    )

    resp = await anonymous.get(f"/status/{page.slug}/partial")

    assert resp.status_code == 200, resp.text[:300]
    assert len(re.findall(r'class="status-card ', resp.text)) == FILTER_GROUPS
    assert resp.text.count("data-group-unresolved") == 2


async def test_the_editor_draws_a_page_past_the_filter_group_cap(
    db: AsyncSession, client: AsyncClient
) -> None:
    page = await _stored_page(db, _filter_groups(FILTER_GROUPS + 2))

    resp = await client.get(
        app.url_path_for("status_page_items.index", status_page_id=str(page.id)),
        headers=HX,
    )

    assert resp.status_code == 200, resp.text[:300]
    assert resp.text.count("data-group-unresolved") == 2


async def test_a_page_past_the_filter_group_cap_is_written_back_or_edited_down(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _token(db)
    page = await _stored_page(db, _filter_groups(FILTER_GROUPS + 2))
    read = await client.get(f"{PAGES}/{page.id}", headers=editor)
    items = _written_back(api_body(read))

    as_read = await client.put(
        f"{PAGES}/{page.id}/items", json={"items": items}, headers=editor
    )
    grown = await client.put(
        f"{PAGES}/{page.id}/items",
        json={"items": [*items, *_filter_groups(1)]},
        headers=editor,
    )
    down = await client.put(
        f"{PAGES}/{page.id}/items", json={"items": items[1:]}, headers=editor
    )

    assert as_read.status_code == 200, as_read.text[:300]
    assert grown.status_code == 422, grown.text[:300]
    assert f"at most {FILTER_GROUPS + 2} filter groups" in grown.text
    assert down.status_code == 200, down.text[:300]
    assert len(api_body(down)["items"]) == FILTER_GROUPS + 1


async def test_the_web_editor_edits_a_page_past_the_cap_down(
    db: AsyncSession, client: AsyncClient
) -> None:
    page_id = (await _stored_page(db, _filter_groups(FILTER_GROUPS + 2))).id
    drawn = (await StatusPageCoreService.get_status_page(db, page_id)).updated_at

    removed = await client.delete(
        app.url_path_for(
            "status_page_items.delete", status_page_id=str(page_id), item_index=0
        ),
        headers={**HX, "X-Page-Version": drawn.isoformat()},
    )
    refused = await _add_group(client, page_id, "{}")
    db.expire_all()
    stored = await StatusPageCoreService.get_status_page(db, page_id)
    reordered = await StatusPageCoreService.reorder_all_items(
        db,
        page_id,
        [{"type": "group", "oldIndex": i} for i in reversed(range(len(stored.items)))],
    )

    assert removed.status_code == 200, removed.text[:300]
    assert refused.status_code == 422, refused.text[:300]
    assert len(reordered.items) == FILTER_GROUPS + 1


async def test_a_listed_group_past_the_cap_is_written_back_and_never_grown(
    db: AsyncSession, client: AsyncClient, agent: Agent
) -> None:
    checks = [make_check(agent_id=agent.id) for _ in range(GROUP_CHECKS + 2)]
    db.add_all(checks)
    await db.flush()
    ids = [str(c.id) for c in checks]
    over = {"type": "group", "name": "Big", "checks": ids[:-1]}
    small: dict[str, Any] = {"type": "group", "name": "Small", "checks": []}
    editor = await _token(db)
    page_id = (await _stored_page(db, [over, small])).id
    url = f"{PAGES}/{page_id}/items"

    async def put(*items: dict[str, Any]) -> Any:
        return await client.put(url, json={"items": items}, headers=editor)

    as_stored = await put(over, small)
    grown = await put({**over, "checks": ids}, small)
    second = await put(over, {**small, "checks": ids[:-1]})
    new = await client.post(
        PAGES, json={"name": "x", "slug": _slug(), "items": [over]}, headers=editor
    )

    assert as_stored.status_code == 200, as_stored.text[:300]
    for refused in (grown, second):
        assert refused.status_code == 422, refused.text[:300]
        assert f"at most {GROUP_CHECKS} checks" in refused.text
    assert new.status_code == 422, new.text[:300]

    moved = await StatusPageCoreService.reorder_all_items(
        db,
        page_id,
        [
            {"type": "group", "oldIndex": 1, "checks": []},
            {"type": "group", "oldIndex": 0, "checks": over["checks"]},
        ],
    )
    assert [i["name"] for i in moved.items] == ["Small", "Big"]
    with pytest.raises(ValidationException, match=f"at most {GROUP_CHECKS} checks"):
        await StatusPageCoreService.reorder_all_items(
            db,
            page_id,
            [
                {"type": "group", "oldIndex": 0, "checks": []},
                {"type": "group", "oldIndex": 1, "checks": ids},
            ],
        )

    down = await put({**over, "checks": ids[:5]}, small)
    assert down.status_code == 200, down.text[:300]


# ---- the render's cost stops growing at the cap ----------------------------


class _StatementCounter:
    def __init__(self) -> None:
        self.count = 0

    def __call__(self, *args: object, **kwargs: object) -> None:
        self.count += 1


async def _statements(client: AsyncClient, url: str) -> int:
    counter = _StatementCounter()
    event.listen(Engine, "before_cursor_execute", counter)
    try:
        resp = await client.get(url)
    finally:
        event.remove(Engine, "before_cursor_execute", counter)
    assert resp.status_code == 200, resp.text[:300]
    return counter.count


async def test_statements_stop_growing_at_the_filter_group_cap(
    db: AsyncSession, anonymous: AsyncClient, agent: Agent
) -> None:
    db.add(make_check(agent_id=agent.id))
    await db.flush()
    groups = {"agent_id": str(agent.id)}
    at_cap = await _stored_page(db, _filter_groups(FILTER_GROUPS, groups))
    far_past = await _stored_page(db, _filter_groups(FILTER_GROUPS * 5, groups))

    at = await _statements(anonymous, f"/status/{at_cap.slug}/partial")
    past = await _statements(anonymous, f"/status/{far_past.slug}/partial")

    assert past == at, (
        f"{FILTER_GROUPS} filter groups: {at}, {FILTER_GROUPS * 5}: {past}"
    )


def test_a_render_names_fewer_checks_than_one_statement_binds() -> None:
    """The bulk uptime and bar reads bind each check id once in an IN list, and
    PostgreSQL takes at most 32,767 parameters a statement."""
    assert (MAX_FILTER_GROUPS, MAX_GROUP_CHECKS) == (FILTER_GROUPS, GROUP_CHECKS)
    assert MAX_PAGE_CHECKS + MAX_FILTER_GROUPS * MAX_GROUP_CHECKS < 32_767
