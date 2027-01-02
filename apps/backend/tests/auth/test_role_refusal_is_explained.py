"""A page a role may not open says so where it sends the person: the dashboard."""

from __future__ import annotations

import re

import pytest
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ADMINS_ONLY = "That page is for administrators."
EDITORS_ONLY = "That page is for editors and administrators."


async def _landed(db: AsyncSession, role: str, path: str) -> str:
    """The page a browser shows after asking for `path`."""
    async with web_client_as(db, role) as client:
        del client.headers["HX-Request"]
        shown = await client.get(path, follow_redirects=True)
    assert shown.status_code == 200
    assert shown.url.path == "/dashboard"
    return shown.text


@pytest.mark.parametrize("role", ["viewer", "editor"])
@pytest.mark.parametrize("path", ["/settings", "/scheduler", "/database-health"])
async def test_an_admin_page_says_who_it_is_for(
    db: AsyncSession, role: str, path: str
) -> None:
    text = await _landed(db, role, path)
    assert ADMINS_ONLY in text
    notice = text.split('<div id="refused-notice"')[1].split(ADMINS_ONLY)[0]
    assert re.fullmatch(r'[^<]*<div role="alert".*', notice, re.DOTALL)


async def test_an_editor_page_says_who_it_is_for(db: AsyncSession) -> None:
    text = await _landed(db, "viewer", "/checks/create-form")
    assert EDITORS_ONLY in text


@pytest.mark.parametrize("query", ["", "?error=", "?error=%3Cb%3Eother"])
async def test_the_dashboard_says_nothing_it_was_not_sent(
    db: AsyncSession, query: str
) -> None:
    async with web_client_as(db, "viewer") as client:
        shown = await client.get(f"/dashboard{query}")
    assert shown.status_code == 200
    assert ADMINS_ONLY not in shown.text
    assert EDITORS_ONLY not in shown.text
    assert "refused-notice" not in shown.text


async def test_the_sidebar_names_the_status_pages_as_their_page_does(
    db: AsyncSession,
) -> None:
    async with web_client_as(db, "viewer") as client:
        shown = await client.get("/status-pages")
    assert "Status Pages</a>" in shown.text
    assert "Public Pages" not in shown.text
