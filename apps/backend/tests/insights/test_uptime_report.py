"""Uptime, outages and downtime by tag, status page and check, over the admin API and
MCP."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.status_page_model import StatusPage
from app.schemas.admin_status_page_schema import page_filter
from app.services.core.aggregate_refresh_core_service import (
    AggregateRefreshCoreService,
)
from app.services.core.outage_core_service import KnownOutages, OutageCoreService
from app.services.views._dashboard_render import DashboardRender
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outages import MINUTE, admin_api, outage
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PATH = "checks/uptime-report"
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def _all_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Results are kept for as long as is asked: a test's database is new each day."""

    async def known_from(db: AsyncSession) -> datetime:
        return utc_now() - 365 * DAY

    monkeypatch.setattr(AggregateRefreshCoreService, "results_known_from", known_from)


async def _fleet(db: AsyncSession) -> dict[str, Any]:
    """Three checks: `web` with two outages (5 of 14 results failed), `mail` always up,
    `idle` with no result."""
    now = utc_now()
    agent = make_agent()
    db.add(agent)
    await db.flush()
    made = {
        "web": make_check(
            agent_id=agent.id, display_name="web", tags=["customer:a", "prod"]
        ),
        "mail": make_check(
            agent_id=agent.id, display_name="mail", tags=["customer:a", "customer:b"]
        ),
        "idle": make_check(agent_id=agent.id, display_name="idle", tags=["spare"]),
    }
    db.add_all(made.values())
    await db.flush()
    db.add_all(
        [
            *outage(made["web"], agent, now - 2 * DAY, minutes=3),
            *outage(made["web"], agent, now - 3 * HOUR, minutes=2),
            *(
                make_check_result(
                    check_id=made[name].id, agent_id=agent.id, timestamp=now - n * HOUR
                )
                for name in ("web", "mail")
                for n in range(5, 10)
            ),
        ]
    )
    await db.flush()
    return {**made, "agent": agent}


async def _report(db: AsyncSession, **asked: Any) -> dict[str, dict[str, Any]]:
    async with admin_api(db) as api:
        said = await api.get(PATH, **asked)
    return {group["name"]: group for group in said["groups"]["items"]}


async def test_by_tag(db: AsyncSession) -> None:
    fleet = await _fleet(db)
    report = await _report(db, days=7)
    # The lowest uptime first, and what had no result last.
    assert list(report) == ["prod", "customer:a", "customer:b", "spare"]
    web_uptime = round(100 * 9 / 14, 3)
    assert report["prod"] == {
        "name": "prod",
        "id": None,
        "check_count": 1,
        "uptime_percent": web_uptime,
        "outages": 2,
        "downtime_seconds": 300,
        "worst_checks": [
            {
                "check_id": str(fleet["web"].id),
                "check_name": "web",
                "uptime_percent": web_uptime,
                "outages": 2,
                "downtime_seconds": 300,
            }
        ],
    }
    both = report["customer:a"]
    assert both["uptime_percent"] == round((100 * 9 / 14 + 100) / 2, 3)
    assert (both["check_count"], both["outages"]) == (2, 2)
    assert [each["check_name"] for each in both["worst_checks"]] == ["web"]
    assert report["customer:b"]["uptime_percent"] == 100
    spare = report["spare"]
    assert (spare["uptime_percent"], spare["outages"]) == (None, 0)


async def test_only_what_was_asked_for(db: AsyncSession) -> None:
    await _fleet(db)
    assert list(await _report(db, prefix="Customer:")) == ["customer:a", "customer:b"]
    assert list(await _report(db, group_by="check", tag="customer:a")) == [
        "web",
        "mail",
    ]
    by_check = await _report(db, group_by="check", prefix="w")
    assert list(by_check) == ["web"]
    assert by_check["web"]["worst_checks"] == []
    async with admin_api(db) as api:
        page = await api.get(PATH, page=2, per_page=3)
    assert page["groups"]["total"] == 4
    assert [each["name"] for each in page["groups"]["items"]] == ["spare"]


async def test_by_status_page(db: AsyncSession) -> None:
    """The checks a page names, those in its groups, and those a filter picks."""
    fleet = await _fleet(db)
    web, mail = str(fleet["web"].id), str(fleet["mail"].id)
    pages = [
        ("Named", [{"type": "check", "check_id": web, "order": 0}]),
        (
            "Grouped",
            [
                {"type": "group", "name": "g", "checks": [mail, web], "order": 0},
                {"type": "check", "check_id": web, "order": 1},
                {"type": "check", "check_id": "no id", "order": 2},
            ],
        ),
        (
            "Filtered",
            [
                {
                    "type": "group",
                    "name": "g",
                    "filter": {"tags": ["customer:b"]},
                    "order": 0,
                }
            ],
        ),
        ("Empty", []),
    ]
    made = [
        StatusPage(name=name, slug=name.lower(), items=items, is_public=False)
        for name, items in pages
    ]
    db.add_all(made)
    await db.flush()
    report = await _report(db, group_by="status_page")
    assert {name: each["check_count"] for name, each in report.items()} == {
        "Named": 1,
        "Grouped": 2,
        "Filtered": 1,
        "Empty": 0,
    }
    assert report["Named"]["id"] == str(made[0].id)
    assert (report["Grouped"]["outages"], report["Filtered"]["outages"]) == (2, 0)


@pytest.mark.parametrize(
    ("group", "page", "shown"),
    [
        ({"tags": ["customer:a"]}, None, {"web", "mail"}),
        ({"tags": ["customer:a"], "exclude_tags": ["prod"]}, None, {"mail"}),
        ({}, {"tags": ["customer:b"]}, {"mail"}),
        ({"tags": ["prod"]}, {"tags": ["customer:b"]}, set()),
        ({}, {"agent_id": "of nobody"}, set()),
    ],
    ids=["tags", "without_tags", "page_tags", "both", "unreadable"],
)
async def test_a_page_counts_the_checks_it_shows(
    db: AsyncSession,
    group: dict[str, Any],
    page: dict[str, Any] | None,
    shown: set[str],
) -> None:
    """Neither what a group's **Without tags** leaves out nor what the page's own filter
    does. A filter nobody can read shows nothing."""
    await _fleet(db)
    made = StatusPage(
        name="Shown",
        slug="shown",
        is_public=False,
        items=[{"type": "group", "name": "g", "filter": group, "order": 0}],
        config={"filter": page} if page else None,
    )
    db.add(made)
    await db.flush()
    drawn = await DashboardRender.match_filter_groups(
        db, made.items, page_filter(made.config)
    )
    assert {check.display_name for check in drawn[0].checks} == shown
    report = await _report(db, group_by="status_page")
    assert report["Shown"]["check_count"] == len(shown)


@pytest.mark.parametrize("on_page", [None, "other"])
async def test_a_groups_agent_and_the_pages_are_both_asked_for(
    db: AsyncSession, on_page: str | None
) -> None:
    fleet = await _fleet(db)
    agent, other = fleet["agent"], make_agent()
    db.add(other)
    await db.flush()
    filter = {"filter": {"agent_id": str(other.id)}} if on_page else None
    db.add(
        StatusPage(
            name="Shown",
            slug="shown",
            is_public=False,
            items=[
                {
                    "type": "group",
                    "name": "g",
                    "filter": {"agent_id": str(agent.id), "tags": ["customer:a"]},
                    "order": 0,
                }
            ],
            config=filter,
        )
    )
    await db.flush()
    report = await _report(db, group_by="status_page")
    assert report["Shown"]["check_count"] == (0 if on_page else 2)


async def test_an_outage_that_goes_on_counts_until_now(db: AsyncSession) -> None:
    """And one from before the days asked for, from their start."""
    now = utc_now()
    fleet = await _fleet(db)
    db.add_all(
        make_check_result(
            check_id=fleet["idle"].id,
            agent_id=fleet["agent"].id,
            timestamp=now - age,
            success=False,
        )
        for age in (8 * DAY, 7 * DAY + HOUR, 6 * DAY, 3 * DAY, 30 * MINUTE / 60)
    )
    await db.flush()
    idle = (await _report(db, group_by="check", days=7))["idle"]
    assert (idle["uptime_percent"], idle["outages"]) == (0, 1)
    assert abs(idle["downtime_seconds"] - 7 * 86400) < 60


async def test_outages_are_known_only_as_far_back_as_results_are_kept(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fleet(db)
    kept = utc_now() - DAY

    async def known_from(db: AsyncSession) -> datetime:
        return kept

    monkeypatch.setattr(AggregateRefreshCoreService, "results_known_from", known_from)
    async with admin_api(db) as api:
        said = await api.get(PATH, days=90, group_by="check", prefix="web")
    assert datetime.fromisoformat(said["outages_known_since"]) == kept
    assert datetime.fromisoformat(said["since"]) < kept - 88 * DAY
    (web,) = said["groups"]["items"]
    assert (web["outages"], web["uptime_percent"]) == (1, round(100 * 9 / 14, 3))


async def test_what_the_database_keeps_says_since_when(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing pretended: the results of a new database reach back a few days."""
    monkeypatch.undo()
    fleet = await _fleet(db)
    known = await AggregateRefreshCoreService.results_known_from(db)
    assert utc_now() - 3 * DAY <= known <= utc_now()
    assert fleet


async def test_its_outages_are_what_happeneds(db: AsyncSession) -> None:
    await _fleet(db)
    async with admin_api(db) as api:
        said = await api.get("checks/outages", hours=168)
        report = await api.get(PATH, days=7, group_by="check", prefix="web")
    (web,) = report["groups"]["items"]
    lengths = [each["duration_seconds"] for each in said["outages"]]
    assert (web["outages"], web["downtime_seconds"]) == (len(lengths), sum(lengths))


async def test_mcp_and_the_scope_a_status_page_needs(db: AsyncSession) -> None:
    await _fleet(db)
    asked = {"group_by": "status_page"}
    async with mcp_client(
        (await make_mcp_token(db, "viewer", ["checks:read"]))[1]
    ) as mcp:
        said = await mcp.call("uptime_report", {"days": 7})
        refused = await mcp.refused("uptime_report", asked)
        wrong = await mcp.refused("uptime_report", {"days": 8})
    assert {each["name"] for each in said["groups"]["items"]} == set(
        await _report(db, days=7)
    )
    assert "status_pages:read" in refused
    assert "days" in wrong
    async with admin_api(db, scopes=["checks:read"]) as api:
        assert (await api.send("GET", PATH)).status_code == 200
        response = await api.send("GET", PATH, params=asked)
    assert response.status_code == 403
    assert "status_pages:read" in response.text


@pytest.mark.parametrize("params", [{"days": 8}, {"days": "x"}, {"group_by": "agent"}])
async def test_a_bad_question_is_refused(
    db: AsyncSession, params: dict[str, Any]
) -> None:
    async with admin_api(db) as api:
        assert (await api.send("GET", PATH, params=params)).status_code == 422


async def test_too_many_outages_say_since_when(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fleet(db)
    read = OutageCoreService.begun_since

    async def one_run(*args: Any, **named: Any) -> KnownOutages:
        return await read(*args, **{**named, "limit": 1})

    monkeypatch.setattr(OutageCoreService, "begun_since", one_run)
    async with admin_api(db) as api:
        said = await api.get(PATH, days=7, group_by="check", prefix="web")
    assert said["groups"]["items"][0]["outages"] == 1
    since = utc_now() - datetime.fromisoformat(said["outages_known_since"])
    assert abs(since - 3 * HOUR) < MINUTE
