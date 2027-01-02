"""Status pages over MCP: an AI client with nothing else builds a page of groups
that fill themselves by tag, and gives a person its address.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from app.background.maintenance_handlers import status_page_delete
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.mcp.tools import status_pages
from app.models.maintenance_job_model import MaintenanceJob
from app.models.status_page_model import StatusPage
from app.schemas.admin_status_page_schema import MAX_FILTER_GROUPS, MAX_ITEMS
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_check_result, make_user
from fixtures.mcp_client import BASE_URL, make_mcp_token, mcp_client
from httpx import ASGITransport
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# The page's groups: the title a person reads, and the tag that fills it.
GROUPS = [
    ("Network", "fn-network"),
    ("Compute", "fn-compute"),
    ("Storage and backup", "fn-storage-backup"),
    ("Core services", "fn-core-services"),
    ("Servers", "fn-servers"),
    ("Production sites", "fn-sites-prod"),
    ("Development sites", "fn-sites-dev"),
]
CHECKS = 111

READS = {"list_status_pages", "get_status_page"}
WRITES = {
    "create_status_page",
    "update_status_page",
    "set_status_page_items",
    "delete_status_page",
}


async def _editor(db: AsyncSession) -> str:
    return (await make_mcp_token(db, "editor", ["*"]))[1]


@pytest_asyncio.fixture
async def browser(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """A person's browser on the web app, signed out until `_sign_in`."""
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as client:
        yield client
    limiter.reset()


async def _sign_in(db: AsyncSession, browser: httpx.AsyncClient) -> None:
    user = make_user(role="viewer")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    browser.cookies.set(settings.security.session_cookie_name, session)


async def _tagged_checks(db: AsyncSession) -> tuple[UUID, dict[str, int]]:
    """111 checks, one function tag each, one of the network's failing; their agent
    and how many each tag has."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    counts: dict[str, int] = {}
    for n in range(CHECKS):
        tag = GROUPS[n % len(GROUPS)][1]
        counts[tag] = counts.get(tag, 0) + 1
        check = make_check(
            agent_id=agent.id, display_name=f"{tag}-{counts[tag]:02}", tags=[tag]
        )
        db.add(check)
        await db.flush()
        failing = check.display_name == "fn-network-02"
        db.add(
            make_check_result(check_id=check.id, agent_id=agent.id, success=not failing)
        )
    await db.flush()
    return agent.id, counts


def _filter_group(name: str, tag: str) -> dict[str, Any]:
    return {
        "type": "group",
        "name": name,
        "filter": {"tags": [tag]},
        "sort_by": "status",
        "sort_direction": "desc",
    }


def _sections(html: str) -> dict[str, str]:
    """The drawn page's text, cut at each group's title."""
    starts = [
        (m.start(), title)
        for title, _ in GROUPS
        if (m := re.search(rf">\s*{re.escape(title)}\s*</span>\s*</h2>", html))
    ]
    assert len(starts) == len(GROUPS), [title for _, title in starts]
    ends = [start for start, _ in starts[1:]] + [len(html)]
    return {
        title: html[start:end] for (start, title), end in zip(starts, ends, strict=True)
    }


async def test_a_client_builds_a_dashboard_grouped_by_function(
    db: AsyncSession, browser: httpx.AsyncClient
) -> None:
    agent_id, counts = await _tagged_checks(db)

    async with mcp_client(await _editor(db)) as mcp:
        created = await mcp.call(
            "create_status_page",
            {
                "name": "Infrastructure",
                "slug": "infrastructure",
                "description": "Everything we run, by function",
                "items": [_filter_group(name, tag) for name, tag in GROUPS],
            },
        )
        read = await mcp.call("get_status_page", {"status_page_id": created["id"]})
        failing = await mcp.call("list_checks", {"tag": "fn-network", "status": "down"})

    assert read == created
    assert read["is_public"] is False
    assert read["url"] == f"{BASE_URL}/status/infrastructure"
    # A title is its own, never the tag.
    assert [(i["name"], i["filter"]["tags"]) for i in read["items"]] == [
        (name, [tag]) for name, tag in GROUPS
    ]
    # The client can answer "which are failing?" itself.
    assert [c["display_name"] for c in failing["items"]] == ["fn-network-02"]

    # What a person sees at the address: private, so sign in first.
    path = read["url"].removeprefix(BASE_URL)
    assert (await browser.get(path)).status_code == 307
    await _sign_in(db, browser)
    page = await browser.get(path)
    assert page.status_code == 200, page.text[:300]
    sections = _sections(page.text)
    for name, tag in GROUPS:
        assert sections[name].count(f"{tag}-") >= counts[tag], name
        assert f"{counts[tag]} services" in sections[name], name
        assert ("1 Issue" in sections[name]) is (tag == "fn-network"), name
    # The failing check comes first in its group.
    drawn = re.findall(r"fn-network-\d\d", sections["Network"])
    assert drawn[0] == "fn-network-02"

    # A check tagged later appears by itself.
    db.add(
        make_check(agent_id=agent_id, display_name="late-switch", tags=["fn-network"])
    )
    await db.flush()
    later = _sections((await browser.get(path)).text)
    assert "late-switch" in later["Network"]
    assert f"{counts['fn-network'] + 1} services" in later["Network"]


async def test_a_page_is_changed_and_its_items_replaced(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    checks = [make_check(agent_id=agent.id) for _ in range(3)]
    db.add_all(checks)
    await db.flush()
    ids = [str(c.id) for c in checks]

    async with mcp_client(await _editor(db)) as mcp:
        page_id = (await mcp.call("create_status_page", {"name": "A", "slug": "a"}))[
            "id"
        ]
        renamed = await mcp.call(
            "update_status_page",
            {
                "status_page_id": page_id,
                "changes": {"name": "Ops", "slug": "ops", "is_public": True},
            },
        )
        laid_out = await mcp.call(
            "set_status_page_items",
            {
                "status_page_id": page_id,
                "items": [
                    {"type": "group", "name": "Core", "checks": ids[:2]},
                    {"type": "check", "check_id": ids[2]},
                ],
            },
        )
        public = await mcp.call("list_status_pages", {"is_public": True})
        private = await mcp.call("list_status_pages", {"is_public": False})

    assert (renamed["name"], renamed["url"]) == ("Ops", f"{BASE_URL}/status/ops")
    assert laid_out["items"][0]["checks"] == ids[:2]
    assert laid_out["items"][1]["check_id"] == ids[2]
    assert [p["url"] for p in public["items"]] == [f"{BASE_URL}/status/ops"]
    assert private["items"] == []
    db.expire_all()
    stored = await db.get(StatusPage, UUID(page_id))
    assert stored is not None and len(stored.items) == 2


async def test_a_delete_queues_the_job_that_removes_the_page(db: AsyncSession) -> None:
    async with mcp_client(await _editor(db)) as mcp:
        page_id = (await mcp.call("create_status_page", {"name": "A", "slug": "a"}))[
            "id"
        ]
        queued = await mcp.call("delete_status_page", {"status_page_id": page_id})
        job = await mcp.call("get_maintenance_job", {"job_id": queued["id"]})

    assert (job["kind"], job["target_id"]) == ("status_page_delete", page_id)
    row = await db.get(MaintenanceJob, UUID(queued["id"]))
    assert row is not None
    await status_page_delete.handle(db, row)
    db.expire_all()
    assert (
        await db.scalar(select(StatusPage).where(StatusPage.id == UUID(page_id)))
        is None
    )


async def test_what_the_page_rules_refuse_is_said_to_the_client(
    db: AsyncSession,
) -> None:
    group = _filter_group("G", "t")
    async with mcp_client(await _editor(db)) as mcp:
        page_id = (await mcp.call("create_status_page", {"name": "A", "slug": "a"}))[
            "id"
        ]
        taken = await mcp.refused("create_status_page", {"name": "B", "slug": "a"})
        too_many = await mcp.refused(
            "set_status_page_items",
            {"status_page_id": page_id, "items": [group] * (MAX_FILTER_GROUPS + 1)},
        )
        both = await mcp.refused(
            "set_status_page_items",
            {"status_page_id": page_id, "items": [{**group, "checks": []}]},
        )
        unknown = str(uuid4())
        missing = await mcp.refused(
            "set_status_page_items",
            {
                "status_page_id": page_id,
                "items": [{"type": "check", "check_id": unknown}],
            },
        )

    assert "slug" in taken
    assert f"{MAX_FILTER_GROUPS} filter groups" in too_many
    assert "either checks or a filter" in both
    assert unknown in missing


async def test_who_may_call_the_status_page_tools(db: AsyncSession) -> None:
    async def shown(role: str, scopes: list[str]) -> set[str]:
        async with mcp_client((await make_mcp_token(db, role, scopes))[1]) as mcp:
            return set(await mcp.tools()) & (READS | WRITES)

    assert await shown("editor", ["status_pages:read", "status_pages:write"]) == (
        READS | WRITES
    )
    assert await shown("editor", ["*:read"]) == READS
    assert await shown("viewer", ["*"]) == READS
    assert await shown("editor", ["checks:*"]) == set()


async def test_the_tools_explain_themselves(db: AsyncSession) -> None:
    """A client that reads only the tool list learns the item types, the caps, that a
    page is private by default, and what a schema's references mean."""
    async with mcp_client(await _editor(db)) as mcp:
        tools = await mcp.tools()

    for name in ("create_status_page", "set_status_page_items"):
        description = tools[name]["description"]
        for told in (
            '"type": "check"',
            '"type": "group"',
            '"filter"',
            '"checks"',
            f"{MAX_ITEMS} items",
            f"{MAX_FILTER_GROUPS} filter groups",
        ):
            assert told in description, (name, told)
    assert "private" in tools["create_status_page"]["description"]
    assert tools["delete_status_page"]["annotations"]["destructiveHint"] is True
    for tool in status_pages.TOOLS:
        schema = tool.inputSchema
        for name in re.findall(r'"#/\$defs/(\w+)"', json.dumps(schema)):
            assert name in schema["$defs"], (tool.name, name)


@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        ("desc", ["down", "none", "fast", "slow"]),
        ("asc", ["fast", "slow", "none", "down"]),
    ],
)
async def test_a_group_sorted_by_status_takes_checks_with_no_result(
    db: AsyncSession,
    browser: httpx.AsyncClient,
    direction: str,
    expected: list[str],
) -> None:
    """Failing first with desc, as the editor's button says; the fastest first among
    checks of one status, either way."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    ids: list[UUID] = []
    for name, success, latency in (
        ("slow", True, 90.0),
        ("none", None, 0.0),
        ("down", False, 5.0),
        ("fast", True, 1.0),
    ):
        check = make_check(agent_id=agent.id, display_name=f"sorted-{name}")
        db.add(check)
        await db.flush()
        ids.append(check.id)
        if success is not None:
            db.add(
                make_check_result(
                    check_id=check.id,
                    agent_id=agent.id,
                    success=success,
                    latency_ms=latency,
                )
            )
    await db.flush()

    page = StatusPage(
        slug="sorted",
        name="Sorted",
        is_public=True,
        items=[
            {
                "type": "group",
                "name": "All",
                "checks": [str(i) for i in ids],
                "sort_by": "status",
                "sort_direction": direction,
            }
        ],
    )
    db.add(page)
    await db.flush()

    shown = await browser.get("/status/sorted")

    assert shown.status_code == 200, shown.text[:300]
    drawn = re.findall(r">\s*(sorted-(?:slow|none|down|fast))\s*<", shown.text)
    assert list(dict.fromkeys(drawn)) == [f"sorted-{name}" for name in expected]
