"""The Status Pages list opens every page it names, private ones included.

A signed-in user may read a private page at /status/{slug}, so its row links to it
as a public page's does: from its name, its path and the view button. Each test
follows the links the list draws, as the browser would.
"""

from __future__ import annotations

import re
from html import unescape

import pytest
from app.core.rate_limit import limiter
from app.models.status_page_model import StatusPage
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_LINK = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.DOTALL)
_ATTR = re.compile(r'([\w-]+)="([^"]*)"')


@pytest.fixture(autouse=True)
def _fresh_limits() -> None:
    limiter.reset()


async def _page(db: AsyncSession, *, is_public: bool) -> StatusPage:
    kind = "public" if is_public else "private"
    page = StatusPage(
        name=f"The {kind} one",
        slug=f"list-{kind}",
        is_public=is_public,
        items=[],
        config={"status_bar_minutes": 60},
    )
    db.add(page)
    await db.flush()
    return page


async def _row(client: AsyncClient, page: StatusPage) -> str:
    listed = await client.get("/status-pages")
    assert listed.status_code == 200
    found = re.search(
        rf'<tr id="status-page-{page.id}">.*?</tr>', listed.text, re.DOTALL
    )
    assert found, "the page is not in the list"
    return found[0]


def _links(markup: str) -> list[tuple[dict[str, str], str]]:
    return [
        ({k: unescape(v) for k, v in _ATTR.findall(attrs)}, body)
        for attrs, body in _LINK.findall(markup)
    ]


def _hx_get(markup: str, label: str) -> str:
    """The address the button labelled `label` (its title or text) loads."""
    for attrs, body in re.findall(r"<button\b([^>]*)>(.*?)</button>", markup, re.S):
        named = dict(_ATTR.findall(attrs))
        if named.get("title") == label or label in body:
            assert named["hx-target"] == "#panel-container"
            return unescape(named["hx-get"])
    raise AssertionError(f"no {label} button")


@pytest.mark.parametrize("role", ["viewer", "editor"])
@pytest.mark.parametrize("is_public", [True, False])
async def test_name_path_and_view_button_open_the_page(
    db: AsyncSession, role: str, is_public: bool
) -> None:
    page = await _page(db, is_public=is_public)
    async with web_client_as(db, role) as client:
        links = _links(await _row(client, page))
        opening = [
            (attrs, body)
            for attrs, body in links
            if attrs["href"] == f"/status/{page.slug}"
        ]

        assert [page.name in body for _, body in opening] == [True, False, False]
        assert [f"/status/{page.slug}" in body for _, body in opening] == [
            False,
            True,
            False,
        ]
        assert opening[2][0]["title"] == (
            "View public page"
            if is_public
            else "View private page (signed-in users only)"
        )
        for attrs, _ in opening:
            opened = await client.get(attrs["href"])
            assert opened.status_code == 200
            assert page.name in opened.text


@pytest.mark.parametrize("role", ["editor", "admin"])
@pytest.mark.parametrize("is_public", [True, False])
async def test_the_manage_link_opens_a_page_that_links_to_the_status_page(
    db: AsyncSession, role: str, is_public: bool
) -> None:
    page = await _page(db, is_public=is_public)
    async with web_client_as(db, role) as client:
        manage = next(
            attrs["href"]
            for attrs, _ in _links(await _row(client, page))
            if attrs.get("title") == "Manage Items"
        )
        managed = await client.get(manage)

        assert managed.status_code == 200
        assert page.name in managed.text
        assert f"/status/{page.slug}" in [
            attrs["href"] for attrs, _ in _links(managed.text)
        ]


async def test_the_create_and_edit_buttons_open_forms_that_save(
    db: AsyncSession,
) -> None:
    page = await _page(db, is_public=False)
    async with web_client_as(db, "editor") as client:
        listed = await client.get("/status-pages")
        blank = await client.get(_hx_get(listed.text, "New Status Page"))
        filled = await client.get(_hx_get(await _row(client, page), "Edit"))
        assert blank.status_code == filled.status_code == 200
        create = re.search(r'hx-post="([^"]+)"', blank.text)
        update = re.search(r'hx-post="([^"]+)"', filled.text)
        assert create and update

        made = await client.post(create[1], data={"name": "Made", "slug": "made-here"})
        saved = await client.post(
            update[1], data={"name": "Renamed", "slug": page.slug}
        )

        assert made.status_code == saved.status_code == 200
        after = (await client.get("/status-pages")).text
        assert "/status/made-here" in after
        assert "Renamed" in after


async def test_a_viewer_is_shown_no_control_that_would_be_refused(
    db: AsyncSession,
) -> None:
    page = await _page(db, is_public=False)
    async with web_client_as(db, "viewer") as client:
        listed = (await client.get("/status-pages")).text
        managed = (await client.get(f"/status-pages/{page.id}/manage")).text

        assert "/status-pages/create-form" not in listed
        assert f"/status-pages/{page.id}/manage" not in listed
        assert f"/status-pages/{page.id}/edit-form" not in listed + managed
        refused = await client.post(
            f"/status-pages/{page.id}/update", data={"name": "x", "slug": "x"}
        )
        assert "HX-Redirect" in refused.headers, "a viewer's edit was taken"
