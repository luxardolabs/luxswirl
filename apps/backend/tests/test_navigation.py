"""The links every page shares come from one list, and each role is offered its own."""

from __future__ import annotations

import re

import pytest
from app.main import app
from app.services.views.navigation_view_service import (
    NAVIGATION,
    NavEntry,
    NavigationViewService,
    NavItem,
)
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

EVERYONES = [
    ("Dashboard", "/dashboard"),
    ("Outages", "/outages"),
    ("Jobs", "/jobs"),
    ("Status Pages", "/status-pages"),
    ("Alerting", "/alerting"),
    ("Notification Logs", "/notification-logs"),
    ("Maintenance", "/maintenance-windows"),
    ("Reports", "/summary-reports"),
    ("Agents", "/agents"),
]
ADMINS = [
    ("Settings", "/settings"),
    ("Scheduler", "/scheduler"),
    ("Database Health", "/database-health"),
]


def _request(path: str, **state: object) -> Request:
    return Request(
        {"type": "http", "app": app, "headers": [], "path": path, "state": state}
    )


def _links(items: tuple[NavItem, ...]) -> list[NavItem]:
    return [
        link
        for item in items
        for link in (*([item] if item.url else []), *_links(item.children))
    ]


def _sidebar(markup: str) -> list[tuple[str, str]]:
    """The sidebar's links in order, as (text, address)."""
    aside = markup.split("<aside", 1)[1].split("</aside>", 1)[0]
    return [
        (text.rpartition(">")[2].strip(), href)
        for href, text in re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', aside, re.S)
    ]


@pytest.mark.integration
@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
async def test_the_sidebar_offers_a_role_its_links_in_order(
    db: AsyncSession, role: str
) -> None:
    async with web_client_as(db, role) as client:
        page = (await client.get("/dashboard")).text
    assert _sidebar(page) == EVERYONES + (ADMINS if role == "admin" else [])
    # The reader's own panel, signing out and the collapse are everyone's.
    aside = page.split("<aside", 1)[1].split("</aside>", 1)[0]
    for part in ('hx-get="/profile"', 'action="/logout"', "data-toggle-sidebar"):
        assert part in aside
    # One link is the page's own.
    assert re.findall(r'<a href="([^"]+)" aria-current="page"', aside) == ["/dashboard"]


@pytest.mark.integration
async def test_a_page_beneath_a_link_marks_it_and_its_own_tab(
    db: AsyncSession,
) -> None:
    async with web_client_as(db, "admin") as client:
        page = (await client.get("/settings/alerts")).text
    current = re.findall(r'<a href="([^"]+)" aria-current="page"', page)
    assert current == ["/settings", "/settings/alerts"]


@pytest.mark.unit
def test_every_link_has_an_icon_that_exists_where_the_sidebar_draws_one() -> None:
    from_sidebar = [
        entry
        for group in ("main", "configuration", "system")
        for entry in NAVIGATION[group]
    ]

    def named(entry: NavEntry) -> list[NavEntry]:
        return [entry, *(deep for child in entry.children for deep in named(child))]

    links = [e for entry in from_sidebar for e in named(entry) if e.route]
    assert len(links) == len(EVERYONES) + len(ADMINS)
    assert all(link.icon for link in links)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("state", "offered"),
    [
        ({}, True),
        ({"reader_is_admin": True}, True),
        ({"reader_is_admin": False}, False),
    ],
)
def test_an_administrators_links_are_left_out_for_a_reader_known_to_be_none(
    state: dict[str, object], offered: bool
) -> None:
    groups = NavigationViewService(_request("/x", **state)).get_navigation().groups
    for name in ("configuration", "system", "settings"):
        assert bool(_links(groups[name])) is offered, name
    assert len(_links(groups["main"])) == len(EVERYONES)
