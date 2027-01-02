"""What a public status page says: its verdict, its counts, its bars and groups,
on first load and in the refresh an open page asks for."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from _paths import BACKEND_ROOT
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.status_page_model import StatusPage
from app.services.views.status_pages_view_service import public_renders
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.heartbeats import make_heartbeat, set_calls, stored_result
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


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


async def _agent(db: AsyncSession, **fields: Any) -> Agent:
    agent = make_agent(**fields)
    db.add(agent)
    await db.flush()
    return agent


async def _check(
    db: AsyncSession, agent: Agent, ok: bool | None, **fields: Any
) -> Check:
    check = make_check(agent_id=agent.id, **fields)
    db.add(check)
    await db.flush()
    if ok is not None:
        await _ran(db, check, agent.id, ok)
    return check


async def _ran(
    db: AsyncSession, check: Check, agent_id: UUID, ok: bool, ago: float = 0
) -> None:
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=agent_id,
            success=ok,
            timestamp=utc_now() - timedelta(seconds=ago),
        )
    )
    await db.flush()


async def _page(db: AsyncSession, items: list[dict[str, Any]]) -> StatusPage:
    page = StatusPage(
        name="Ops", slug=f"p-{uuid4().hex[:8]}", is_public=True, items=items
    )
    db.add(page)
    await db.flush()
    return page


def _alone(check: Check) -> dict[str, Any]:
    return {"type": "check", "order": 0, "check_id": str(check.id)}


@pytest.mark.parametrize(
    ("ok", "latency", "shown"),
    [(None, None, "—"), (False, None, "—"), (True, 0.4, "0ms"), (True, 84.0, "84ms")],
)
async def test_a_card_says_a_latency_only_where_one_was_measured(
    visitor: AsyncClient,
    db: AsyncSession,
    ok: bool | None,
    latency: float | None,
    shown: str,
) -> None:
    agent = await _agent(db)
    check = await _check(db, agent, None, check_type="ping")
    if ok is not None:
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                success=ok,
                timestamp=utc_now(),
                latency_ms=latency,
            )
        )
        await db.flush()
    page = await _page(db, [_alone(check)])

    body = (await visitor.get(f"/status/{page.slug}")).text

    beside_the_type = re.search(
        r'title="ping">.*?<span class="text-xs font-medium"[^>]*>(.*?)</span>',
        body,
        re.DOTALL,
    )
    assert beside_the_type is not None
    assert beside_the_type[1].strip() == shown


async def test_the_refresh_carries_the_overall_status(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    check = await _check(db, agent, True)
    page = await _page(db, [_alone(check)])
    assert "All Systems Operational" in (await visitor.get(f"/status/{page.slug}")).text

    await _ran(db, check, agent.id, False, ago=-1)
    public_renders.clear()
    refresh = (await visitor.get(f"/status/{page.slug}/partial?time_range=60")).text

    assert "Service Outage" in refresh
    assert "1 of 1 services are down" in refresh


async def test_a_disabled_check_is_unknown(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    page = await _page(
        db, [_alone(await _check(db, await _agent(db), False, enabled=False))]
    )

    body = (await visitor.get(f"/status/{page.slug}")).text

    assert "Status Unknown" in body
    assert "Service Outage" not in body


async def test_a_check_in_two_places_counts_once(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    down = await _check(db, agent, False, tags=["core"])
    up = await _check(db, agent, True)
    group = {"type": "group", "order": 2, "name": "g", "filter": {"tags": ["core"]}}
    page = await _page(db, [_alone(down), _alone(up), group])

    body = (await visitor.get(f"/status/{page.slug}")).text

    assert "1 of 2 services experiencing issues" in body
    assert "50.0%" in body


async def test_a_failure_is_drawn_whatever_else_its_minute_held(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    check = await _check(db, agent, None)
    await _ran(db, check, agent.id, True, ago=300)
    await _ran(db, check, agent.id, False, ago=315)
    await _ran(db, check, agent.id, True, ago=600)
    page = await _page(db, [_alone(check)])

    body = (await visitor.get(f"/status/{page.slug}/partial")).text

    bars = re.findall(r'title="(\d+)m ago - (✓ Up|✗ Down|No data)', body)
    assert len(bars) == 30
    assert [bar for bar in bars if bar[1] != "No data"] == [
        ("10", "✓ Up"),
        ("5", "✗ Down"),
    ]


async def test_a_day_with_a_failure_never_reads_100_percent(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    check = await _check(db, agent, None)
    now = utc_now()
    # Enough results for one failure in them to round away at two places.
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=n != 100,
            timestamp=now - timedelta(seconds=n / 10),
        )
        for n in range(20_500)
    )
    await db.flush()
    page = await _page(db, [_alone(check)])

    body = (await visitor.get(f"/status/{page.slug}/partial")).text

    assert "99.99%" in body
    assert "Last failure at" in body


async def test_an_agent_that_always_fails_shows_in_the_bars(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    good, bad = await _agent(db, tags=["r"]), await _agent(db, tags=["r"])
    check = await _check(
        db, good, None, assignment_mode="replicate", agent_selector={"tags": ["r"]}
    )
    for minute in range(3):
        await _ran(db, check, good.id, True, ago=60 * minute)
        await _ran(db, check, bad.id, False, ago=60 * minute + 15)
    page = await _page(db, [_alone(check)])

    body = (await visitor.get(f"/status/{page.slug}")).text

    assert "Service Outage" in body
    assert "✗ Down" in body
    assert "✓ Up" not in body


def _drawn(body: str) -> list[tuple[str, str]]:
    """Each bar that holds a result: how long ago, and up or down."""
    return re.findall(r'title="(\d+)m ago - (✓ Up|✗ Down)', body)


@pytest.mark.parametrize("minutes", [30, 120])
async def test_a_failure_stamped_ahead_is_drawn_in_the_current_bar(
    visitor: AsyncClient, db: AsyncSession, minutes: int
) -> None:
    agent = await _agent(db)
    check = await _check(db, agent, None)
    # The start of the next five-minute bar, or a minute into it: at most 300 s
    # ahead, which a report may be.
    now = utc_now()
    ahead = 300 - now.timestamp() % 300
    await _ran(db, check, agent.id, True, ago=0)
    await _ran(db, check, agent.id, False, ago=-(ahead if ahead > 45 else ahead + 45))
    page = await _page(db, [_alone(check)])

    url = f"/status/{page.slug}/partial?time_range={minutes}"
    body = (await visitor.get(url)).text

    assert "Service Outage" in body
    assert _drawn(body) == [("0", "✗ Down")]


@pytest.mark.parametrize("minutes", [30, 120])
async def test_a_slow_clocks_results_are_drawn_when_they_ran(
    visitor: AsyncClient, db: AsyncSession, minutes: int
) -> None:
    """Forty minutes slow: each result is drawn forty minutes after its stamp,
    but one stamped before the clock fell behind stays where it is."""
    slow = await _agent(db, clock_behind_seconds=2400)
    right = await _agent(db)
    late, on_time = await _check(db, slow, None), await _check(db, right, None)
    await _ran(db, late, slow.id, False, ago=2400 + 5)
    await _ran(db, late, slow.id, True, ago=20 * 60)
    await _ran(db, on_time, right.id, False, ago=2400 + 5)
    page = await _page(db, [_alone(late)])
    other = await _page(db, [_alone(on_time)])

    query = f"partial?time_range={minutes}"
    body = (await visitor.get(f"/status/{page.slug}/{query}")).text
    control = (await visitor.get(f"/status/{other.slug}/{query}")).text

    drawn = _drawn(body)
    assert ("0", "✗ Down") in drawn or ("5", "✗ Down") in drawn
    assert [int(ago) // 5 in (3, 4) for ago, how in drawn if how == "✓ Up"] == [True]
    assert ("0", "✗ Down") not in _drawn(control)


def _groups(html: str) -> list[tuple[str, bool]]:
    """Each group's element id, and whether it is drawn open."""
    return [
        (tag[1], tag[0].rstrip(">").endswith(" open"))
        for tag in (
            (m[0], m[1])
            for m in re.finditer(
                r'<details id="([^"]+)"[^>]*data-status-group[^>]*>', html
            )
        )
    ]


async def test_a_collapsed_group_is_drawn_closed(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db, await _agent(db), True)
    group = {"type": "group", "name": "Core", "checks": [str(check.id)]}
    page = await _page(db, [{**group, "collapsed": True}, group, _alone(check)])

    first = _groups((await visitor.get(f"/status/{page.slug}")).text)
    # Its id is its name's, so what a visitor chose stays with it when it moves.
    moved = await _page(db, [_alone(check), {**group, "name": "Other"}, group])
    second = _groups((await visitor.get(f"/status/{moved.slug}/partial")).text)

    assert [is_open for _, is_open in first] == [False, True]
    assert len({i for i, _ in first + second}) == 3
    assert second[1][0] == first[0][0]


def test_the_refresh_leaves_a_group_as_its_visitor_put_it() -> None:
    script = (BACKEND_ROOT / "static/js/status-page-public.js").read_text()
    group = (BACKEND_ROOT / "templates/web/partials/public_group.html").read_text()

    assert "Idiomorph.defaults.callbacks.beforeAttributeUpdated" in script
    assert "name === 'open' && node.matches('details[data-status-group]')" in script
    assert "data-status-group" in group


# ---- what anyone may ask for is drawn once a while --------------------------


class _Reads:
    """The statements that read check results or a search's rows."""

    def __init__(self) -> None:
        self.results = 0
        self.searches = 0

    def __call__(
        self, conn: object, cursor: object, statement: str, *rest: object
    ) -> None:
        self.results += "check_results" in statement
        self.searches += statement.startswith(
            "SELECT checks.id, checks.display_name, checks.target"
        )


@pytest.fixture
def reads() -> Any:
    seen = _Reads()
    event.listen(Engine, "before_cursor_execute", seen)
    yield seen
    event.remove(Engine, "before_cursor_execute", seen)


async def test_a_public_page_is_drawn_once_for_many_requests(
    visitor: AsyncClient, db: AsyncSession, reads: _Reads
) -> None:
    check = await _check(db, await _agent(db), True)
    page = await _page(db, [_alone(check)])
    first = await visitor.get(f"/status/{page.slug}")
    drawn = reads.results
    assert drawn

    for path in ("", "/partial", "?time_range=30", "/partial?time_range=7"):
        again = await visitor.get(f"/status/{page.slug}{path}")
        assert check.display_name in again.text
    assert (first.status_code, reads.results) == (200, drawn)

    await visitor.get(f"/status/{page.slug}?time_range=60")
    assert reads.results > drawn


async def test_an_edit_shows_at_once_and_a_page_made_private_is_gone_at_once(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    kept, dropped = await _check(db, agent, True), await _check(db, agent, True)
    page = await _page(db, [_alone(kept), _alone(dropped)])
    url = f"/status/{page.slug}/partial"
    assert dropped.display_name in (await visitor.get(url)).text

    page.items = [_alone(kept)]
    page.updated_at = utc_now()
    await db.flush()
    body = (await visitor.get(url)).text
    assert kept.display_name in body
    assert dropped.display_name not in body

    page.is_public = False
    await db.flush()
    for path, status in ((url, 401), (f"/status/{page.slug}", 307)):
        answer = await visitor.get(path)
        assert answer.status_code == status
        assert kept.display_name not in answer.text


async def test_many_search_groups_read_the_checks_once(
    visitor: AsyncClient, db: AsyncSession, reads: _Reads
) -> None:
    agent = await _agent(db)
    for name in ("alpha", "beta", "gamma"):
        await _check(
            db,
            agent,
            True,
            display_name=name,
            check_type="http",
            target=f"https://{name}.example.com",
        )
    page = await _page(
        db,
        [
            {"type": "group", "name": f"g{n}", "filter": {"search": text}}
            for n, text in enumerate(("ALPHA", "beta.example", "nothing"))
        ],
    )

    body = (await visitor.get(f"/status/{page.slug}/partial")).text

    assert reads.searches == 1
    assert ("alpha" in body, "beta" in body, "gamma" in body) == (True, True, False)


async def test_a_late_job_is_drawn_as_late(
    visitor: AsyncClient, db: AsyncSession
) -> None:
    check_id, _ = await make_heartbeat(db, display_name="backup")
    await stored_result(db, check_id, timedelta(days=1))
    await set_calls(db, check_id, due=timedelta(minutes=5), called=-timedelta(days=1))
    alone = {"type": "check", "order": 0, "check_id": str(check_id)}
    group = {"type": "group", "name": "Jobs", "checks": [str(check_id)]}

    for item in (alone, group):
        page = await _page(db, [item])
        drawn = (await visitor.get(f"/status/{page.slug}")).text
        assert re.search(r">\s*Late\s*</p>", drawn), item
        assert "Degraded Performance" in drawn
