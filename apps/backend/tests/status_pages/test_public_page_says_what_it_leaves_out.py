"""A public page that leaves checks out never says all is operational.

A dynamic group shows at most 1,000 of its checks and a page its first 10
dynamic groups. What is left out is told in the headline and on the group's own
line, open or closed, and the checks that are down are the first shown.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.status_page_model import StatusPage
from app.services.views.status_pages_view_service import public_renders
from fixtures.factories import make_agent, make_check, make_check_result
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

GROUP_CHECKS = 1000
FILTER_GROUPS = 10


@pytest_asyncio.fixture
async def visitor(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    public_renders.clear()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        yield c
    limiter.reset()
    public_renders.clear()


@pytest_asyncio.fixture
async def agent(db: AsyncSession) -> Agent:
    row = make_agent()
    db.add(row)
    await db.flush()
    return row


async def _checks(
    db: AsyncSession, agent: Agent, names: list[str], ok: bool | None, **fields: Any
) -> list[Check]:
    checks = [make_check(agent_id=agent.id, display_name=n, **fields) for n in names]
    db.add_all(checks)
    await db.flush()
    if ok is not None:
        now = utc_now()
        db.add_all(
            make_check_result(
                check_id=check.id, agent_id=agent.id, success=ok, timestamp=now
            )
            for check in checks
        )
        await db.flush()
    return checks


async def _body(
    visitor: AsyncClient, db: AsyncSession, items: list[dict[str, Any]]
) -> str:
    page = StatusPage(
        name="Ops", slug=f"p-{uuid4().hex[:8]}", is_public=True, items=items
    )
    db.add(page)
    await db.flush()
    answer = await visitor.get(f"/status/{page.slug}/partial")
    assert answer.status_code == 200, answer.text[:300]
    return answer.text


def _text(html: str) -> str:
    tag = r'<!--.*?-->|<[^>"]*(?:"[^"]*"[^>"]*)*>'
    return " ".join(re.sub(tag, " ", html, flags=re.S).split())


def _headline(body: str) -> str:
    """The page's own verdict, above its items."""
    return _text(body.split("Overall Uptime")[0])


def _group_lines(body: str) -> list[str]:
    """What each group says when it is closed."""
    return [_text(s) for s in re.findall(r"<summary.*?</summary>", body, re.S)]


def _all_of(agent: Agent) -> dict[str, Any]:
    return {
        "type": "group",
        "name": "All",
        "collapsed": True,
        "filter": {"agent_id": str(agent.id)},
    }


async def test_a_down_check_past_the_group_cap_is_shown_first_and_counted(
    visitor: AsyncClient, db: AsyncSession, agent: Agent
) -> None:
    await _checks(db, agent, [f"a{n:04}" for n in range(GROUP_CHECKS)], True)
    await _checks(db, agent, ["zz-payments"], False)

    body = await _body(visitor, db, [_all_of(agent)])

    headline = _headline(body)
    assert "Partial Service Disruption" in headline
    assert "1 of 1001 services experiencing issues" in headline
    assert "some checks are not shown" in headline
    [line] = _group_lines(body)
    assert "1 Issue" in line
    assert "1001 services, 1 not shown" in line
    cards = body.split('class="status-card ')[1:]
    assert len(cards) == GROUP_CHECKS
    assert "zz-payments" in cards[0]


async def test_a_page_that_leaves_checks_out_is_never_all_operational(
    visitor: AsyncClient, db: AsyncSession, agent: Agent
) -> None:
    await _checks(db, agent, [f"a{n:04}" for n in range(GROUP_CHECKS)], True)
    await _checks(db, agent, ["silent"], None)

    body = await _body(visitor, db, [_all_of(agent)])

    headline = _headline(body)
    assert "All Systems Operational" not in headline
    assert "No Known Issues" in headline
    assert "1000 of 1001 services running smoothly" in headline
    assert "1 with no recent results" in headline
    assert "some checks are not shown" in headline
    [line] = _group_lines(body)
    assert "All Operational" not in line
    assert "No Known Issues" in line
    assert "1 with no recent results" in line
    assert "1 not shown" in line


async def test_more_down_than_a_group_shows_is_no_outage_while_one_is_up(
    visitor: AsyncClient, db: AsyncSession, agent: Agent
) -> None:
    await _checks(db, agent, [f"a{n:04}" for n in range(GROUP_CHECKS + 1)], False)
    await _checks(db, agent, ["zz-up"], True)

    body = await _body(visitor, db, [_all_of(agent)])

    assert "Partial Service Disruption" in _headline(body)
    assert "1001 of 1002 services experiencing issues" in _headline(body)
    [line] = _group_lines(body)
    assert "1001 Issues" in line
    assert "2 not shown" in line


async def test_a_page_with_a_group_past_the_limit_is_never_all_operational(
    visitor: AsyncClient, db: AsyncSession, agent: Agent
) -> None:
    await _checks(db, agent, ["fine"], True, tags=["fine"])
    await _checks(db, agent, ["payments"], False, tags=["pay"])
    fine = {"type": "group", "name": "g", "filter": {"tags": ["fine"]}}
    pay = {
        "type": "group",
        "name": "Payments",
        "collapsed": True,
        "filter": {"tags": ["pay"]},
    }

    within = await _body(visitor, db, [fine] * FILTER_GROUPS)
    past = await _body(visitor, db, [*[fine] * FILTER_GROUPS, pay])

    assert "All Systems Operational" in _headline(within)
    assert "not shown" not in _headline(within)
    assert "All Systems Operational" not in _headline(past)
    assert "No Known Issues" in _headline(past)
    assert "some checks are not shown" in _headline(past)
    line = _group_lines(past)[-1]
    assert "Payments" in line
    assert "Not Shown" in line
    assert "0 services" not in line


async def test_a_groups_line_names_its_checks_with_no_recent_result(
    visitor: AsyncClient, db: AsyncSession, agent: Agent
) -> None:
    up = await _checks(db, agent, ["up"], True)
    silent = await _checks(db, agent, ["s1", "s2"], None)

    def group(checks: list[Check]) -> dict[str, Any]:
        return {"type": "group", "name": "g", "checks": [str(c.id) for c in checks]}

    body = await _body(visitor, db, [group(up), group(up + silent)])

    whole, part = _group_lines(body)
    assert "no recent results" not in whole
    assert "3 services, 2 with no recent results" in part


async def test_an_outage_with_a_group_past_the_limit_says_some_are_not_shown(
    visitor: AsyncClient, db: AsyncSession, agent: Agent
) -> None:
    await _checks(db, agent, ["payments"], False, tags=["pay"])
    pay = {"type": "group", "name": "g", "filter": {"tags": ["pay"]}}

    headline = _headline(await _body(visitor, db, [pay] * (FILTER_GROUPS + 1)))

    assert "Service Outage" in headline
    assert "1 of 1 services are down; some checks are not shown" in headline


async def test_a_slow_page_with_a_group_past_the_limit_says_some_are_not_shown(
    visitor: AsyncClient, db: AsyncSession, agent: Agent
) -> None:
    [check] = await _checks(
        db, agent, ["payments"], None, tags=["pay"], latency_warn_ms=500
    )
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=True,
            timestamp=utc_now(),
            latency_ms=900.0,
        )
    )
    await db.flush()
    pay = {"type": "group", "name": "g", "filter": {"tags": ["pay"]}}

    headline = _headline(await _body(visitor, db, [pay] * (FILTER_GROUPS + 1)))

    assert "Degraded Performance" in headline
    assert (
        "1 of 1 services slower than expected, none down; some checks are not shown"
        in headline
    )
