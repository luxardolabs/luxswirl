"""A search on the web matches as much of a check's target as the reader is shown.

An editor or admin reads the target with its credentials masked, so finds a check by
its path: on the dashboard, in what "Select all" acts on, in the rows an action swaps
in and in the status page editor. A viewer reads the scheme, host and port, and a
match on more would answer whether a guess at the rest is right. A status page's
dynamic group is one list for everyone who opens the page, so it stays on the host.
"""

from __future__ import annotations

import re
from html import unescape
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.crud import check_crud
from app.main import app
from app.models.maintenance_job_model import MaintenanceJob
from app.models.status_page_model import StatusPage
from app.services.views.status_pages_view_service import public_renders
from fixtures.factories import make_agent, make_check
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET = "s3cret-Pw9"
TARGET = f"https://monitor:{SECRET}@shop.internal/health/deep?token={SECRET}"
NAME = "the-shop"
# What only an editor or admin is shown, and what nobody is.
PAST_THE_HOST = ["/health", "HEALTH/deep", "?token="]
HIDDEN = [SECRET, SECRET[:5], f"monitor:{SECRET[:3]}", f"token={SECRET[:3]}"]


@pytest.fixture(autouse=True)
def _fresh() -> None:
    limiter.reset()
    public_renders.clear()


async def _check(db: AsyncSession) -> str:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, display_name=NAME, check_type="http", target=TARGET
    )
    other = make_check(
        agent_id=agent.id,
        display_name="the-other",
        check_type="http",
        target="https://other.internal/ready",
    )
    db.add_all([check, other])
    await db.flush()
    return str(check.id)


async def _page(db: AsyncSession, search: str) -> StatusPage:
    page = StatusPage(
        name="Shop status",
        slug="shop-status",
        is_public=True,
        items=[{"type": "group", "name": "Shops", "filter": {"search": search}}],
        config={"status_bar_minutes": 60},
    )
    db.add(page)
    await db.flush()
    return page


async def _dashboard(client: AsyncClient, search: str) -> tuple[bool, str]:
    """Whether the check is listed, and the count the page names."""
    shown = await client.get("/dashboard", params={"search": search})
    assert shown.status_code == 200
    count = re.search(r"Checks \((\d+)\)", shown.text)
    assert count
    return NAME in shown.text.split('id="check-rows"')[1], count[1]


@pytest.mark.parametrize("role", ["editor", "admin"])
@pytest.mark.parametrize("search", PAST_THE_HOST)
async def test_an_editor_finds_a_check_by_its_path(
    db: AsyncSession, role: str, search: str
) -> None:
    await _check(db)
    async with web_client_as(db, role) as client:
        assert await _dashboard(client, search) == (True, "1")


@pytest.mark.parametrize("search", [*PAST_THE_HOST, *HIDDEN])
async def test_a_viewer_does_not(db: AsyncSession, search: str) -> None:
    await _check(db)
    async with web_client_as(db, "viewer") as client:
        assert await _dashboard(client, search) == (False, "0")
        assert await _dashboard(client, "shop.internal") == (True, "1")


@pytest.mark.parametrize("search", HIDDEN)
async def test_no_role_finds_a_check_by_its_credential(
    db: AsyncSession, search: str
) -> None:
    await _check(db)
    page = await _page(db, "")
    async with web_client_as(db, "admin") as client:
        assert await _dashboard(client, search) == (False, "0")
        listed = await client.get(
            f"/status-pages/{page.id}/available-checks", params={"search": search}
        )
        assert listed.status_code == 200
        assert NAME not in listed.text


async def test_select_all_acts_on_the_checks_an_editors_path_search_lists(
    db: AsyncSession,
) -> None:
    check_id = await _check(db)
    async with web_client_as(db, "editor") as client:
        page = await client.get("/dashboard", params={"search": "/health"})
        form = re.search(r'<form id="bulk-action-form".*?</form>', page.text, re.S)
        assert form
        fields = {
            name[1]: unescape(value[1]) if value else ""
            for tag in re.findall(r"<input\b[^>]*>", form[0], re.S)
            if (name := re.search(r'\bname="([^"]*)"', tag))
            for value in [re.search(r'\bvalue="([^"]*)"', tag)]
        }
        answer = await client.post(
            "/checks/bulk-action",
            data=fields | {"select_all": "true", "action": "disable"},
        )

    assert answer.status_code == 200, answer.headers.get("HX-Trigger")
    jobs = (await db.scalars(select(MaintenanceJob))).all()
    assert [job.params["check_ids"] for job in jobs] == [[check_id]]


async def test_the_rows_an_action_swaps_in_are_the_path_searchs(
    db: AsyncSession,
) -> None:
    check_id = await _check(db)
    async with web_client_as(db, "editor") as client:
        answer = await client.post(
            "/checks/bulk-action",
            data={
                "select_all": "false",
                "check_ids": check_id,
                "action": "disable",
                "filter_search": "/health",
            },
        )

    assert answer.status_code == 200
    assert NAME in answer.text
    assert "the-other" not in answer.text


@pytest.mark.parametrize(
    ("role", "found"), [("viewer", False), ("editor", True), ("admin", True)]
)
async def test_the_status_page_editor_lists_what_the_reader_is_shown(
    db: AsyncSession, role: str, found: bool
) -> None:
    await _check(db)
    page = await _page(db, "")
    path = f"/status-pages/{page.id}/available-checks"
    async with web_client_as(db, role) as client:
        by_path = await client.get(path, params={"search": "/health"})
        by_host = await client.get(path, params={"search": "shop.internal"})

    assert by_path.status_code == by_host.status_code == 200
    assert (NAME in by_path.text) is found
    assert NAME in by_host.text


@pytest.mark.parametrize(
    ("search", "found"), [("/health", False), ("shop.internal", True)]
)
async def test_a_dynamic_group_is_the_same_for_an_editor_and_a_visitor(
    db: AsyncSession, search: str, found: bool
) -> None:
    await _check(db)
    page = await _page(db, search)
    shown: list[bool] = []
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as visitor:
        shown.append(NAME in (await visitor.get(f"/status/{page.slug}")).text)
    for role in ("viewer", "editor", "admin"):
        public_renders.clear()
        async with web_client_as(db, role) as client:
            shown.append(NAME in (await client.get(f"/status/{page.slug}")).text)
            if role == "viewer":  # lays no page out
                continue
            managed = await client.get(f"/status-pages/{page.id}/manage")
            items = managed.text.split('id="dashboard-items"')[1]
            shown.append(NAME in items.split('id="add-group-btn"')[0])

    assert shown == [found] * 6


async def test_a_search_for_the_word_all_is_kept_on_the_next_page(
    db: AsyncSession,
) -> None:
    """`all` is a select's word for no filter; typed in a search it is a word."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    db.add_all(
        make_check(agent_id=agent.id, display_name=f"wall-{n:02}", check_type="ping")
        for n in range(11)
    )
    await db.flush()
    async with web_client_as(db, "viewer") as client:
        page = await client.get("/dashboard", params={"search": "all", "per_page": 10})

    links = [unescape(link) for link in re.findall(r'"([^"]*page=2[^"]*)"', page.text)]
    assert links
    assert all("search=all" in link for link in links)


async def test_the_dependents_picker_folds_case_as_the_dashboard_does(
    db: AsyncSession,
) -> None:
    check_id = await _check(db)
    agent = make_agent()
    db.add(agent)
    await db.flush()
    db.add(make_check(agent_id=agent.id, display_name="Hauptstraße", check_type="http"))
    await db.flush()
    async with web_client_as(db, "editor") as client:
        picker = await client.get(
            f"/checks/{check_id}/dependents", params={"search": "HAUPTSTRASSE"}
        )
        dashboard = await client.get("/dashboard", params={"search": "HAUPTSTRASSE"})

    assert "Hauptstraße" in dashboard.text
    assert "Hauptstraße" in picker.text


async def test_the_admin_list_takes_a_search_more_checks_match_than_a_statement_binds(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_id = UUID(await _check(db))

    async def matching(*_args: object, **_kwargs: object) -> list[UUID]:
        return [check_id, *(uuid4() for _ in range(40_000))]

    monkeypatch.setattr(check_crud, "ids_matching_search", matching)

    listed, total = await check_crud.CheckCRUD.list_paginated(db, search="x")

    assert ([check.id for check in listed], total) == ([check_id], 1)
