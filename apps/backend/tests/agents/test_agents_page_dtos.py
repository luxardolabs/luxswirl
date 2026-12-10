"""The agents page renders pending agents and sparklines from core DTOs."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.main import app
from app.models.agent_metric_model import AgentMetric
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


async def test_pending_and_active_agents_render(
    client: AsyncClient, db: AsyncSession
) -> None:
    pending = make_agent(hostname="awaiting-approval", approval_status="pending")
    active = make_agent(
        agent_name="edge-1", approval_status="active", last_seen=utc_now()
    )
    db.add_all([pending, active])
    await db.flush()
    db.add_all(
        [
            AgentMetric(
                agent_id=active.id,
                timestamp=utc_now() - timedelta(minutes=minutes),
                cpu_percent=12.5,
                memory_mb=128,
                queue_depth=0,
                checks_executed=10,
            )
            for minutes in (1, 2, 3)
        ]
    )
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    assert "awaiting-approval" in resp.text
    assert "edge-1" in resp.text


async def test_a_page_of_several_agents_renders_each_ones_check_counts(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Each card loaded (and decrypted) every one of its agent's checks only to
    count them, one agent at a time; the counts now come from one grouped query
    for the page, and must still land on the right card."""
    agents = [
        make_agent(
            agent_name=f"fleet-{n}", approval_status="active", last_seen=utc_now()
        )
        for n in range(3)
    ]
    db.add_all(agents)
    await db.flush()
    for n, agent in enumerate(agents):
        db.add_all(
            [
                make_check(agent_id=agent.id, display_name=f"c{n}_{i}", enabled=i < n)
                for i in range(n + 2)
            ]
        )
        db.add(
            AgentMetric(
                agent_id=agent.id,
                timestamp=utc_now() - timedelta(minutes=1),
                cpu_percent=5.0,
                memory_mb=64,
                queue_depth=0,
                checks_executed=n,
            )
        )
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    for n in range(3):
        assert f"fleet-{n}" in resp.text
        assert (
            f'{n}<span class="text-sm text-dark-text-muted">/{n + 2}</span>'
            in resp.text
        )


async def test_an_agent_with_no_heartbeat_stats_yet_renders(
    client: AsyncClient, db: AsyncSession
) -> None:
    """A freshly registered agent has sent no heartbeat, so every stat column is
    NULL. Building its card must not fail on those NULLs (they rendered a 500
    when the response schema required numbers)."""
    stats = (
        "uptime_seconds",
        "checks_total",
        "checks_active",
        "checks_executed_total",
        "checks_succeeded_total",
        "checks_failed_total",
        "cpu_percent",
        "memory_mb",
        "queue_depth",
    )
    fresh = make_agent(agent_name="just-registered", **dict.fromkeys(stats))
    pending = make_agent(
        hostname="fresh-pending", approval_status="pending", **dict.fromkeys(stats)
    )
    db.add_all([fresh, pending])
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    assert "just-registered" in resp.text
    assert "fresh-pending" in resp.text


async def test_dead_lettered_batches_show_as_a_warning_on_the_card(
    client: AsyncClient, db: AsyncSession
) -> None:
    """A count above zero is shown as a warning badge; zero or never reported
    (an agent older than the field) shows nothing."""
    db.add_all(
        [
            make_agent(agent_name="refused-some", dead_letter_count=3),
            make_agent(agent_name="refused-none", dead_letter_count=0),
            make_agent(agent_name="never-reported", dead_letter_count=None),
        ]
    )
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    assert resp.text.count("dead-lettered") == 1
    assert "3 dead-lettered" in resp.text
    badge = resp.text[: resp.text.index("3 dead-lettered")]
    assert "bg-yellow-600/20" in badge[badge.rindex("<span") :]


async def test_a_fast_clock_shows_as_an_amber_badge_on_the_card(
    client: AsyncClient, db: AsyncSession
) -> None:
    """A clock past a minute fast, within the 5-minute tolerance, shows its
    recorded lead in minutes as a warning; one with no lead shows nothing."""
    db.add_all(
        [
            make_agent(
                agent_name="fast-clock",
                clock_ahead_seconds=182,
                clock_ahead_at=utc_now(),
            ),
            make_agent(agent_name="clock-fine"),
        ]
    )
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    assert resp.text.count("min fast") == 1
    assert "clock 3 min fast" in resp.text
    assert "may be lost" not in resp.text
    badge = resp.text[: resp.text.index("clock 3 min fast")]
    assert "bg-yellow-600/20" in badge[badge.rindex("<span") :]


async def test_a_refusing_clock_shows_as_a_red_badge_on_the_card(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Past the tolerance the agent's newest results may be refused, and the
    badge says so, in red: 310 s and 290 s both round to 5 minutes, but do not
    read alike. It says "may be lost", never "refused": the state holds down
    to 270 s, where results are stored again, and a report's older results
    can be stored while its newest are refused."""
    db.add_all(
        [
            make_agent(
                agent_name="refusing-clock",
                clock_ahead_seconds=310,
                clock_ahead_at=utc_now(),
            ),
            make_agent(
                agent_name="fast-clock",
                clock_ahead_seconds=290,
                clock_ahead_at=utc_now(),
            ),
        ]
    )
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    assert resp.text.count("clock 5 min fast: results may be lost") == 1
    assert resp.text.count("min fast") == 2
    assert "results refused" not in resp.text
    badge = resp.text[: resp.text.index("clock 5 min fast: results may be lost")]
    assert "bg-red-600/20" in badge[badge.rindex("<span") :]
    tooltip = badge[badge.rindex("<span title=") :]
    assert "passed that line" in tooltip


async def test_results_lost_to_a_fast_stamp_show_as_a_red_badge_for_a_day(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Results refused as stamped ahead show as a red count beside the
    dead-letter badge while the last refusal is within 24 hours; an older
    one, or none, shows nothing. The clock badge is apart: a right clock
    shows none."""
    db.add_all(
        [
            make_agent(
                agent_name="lost-recently",
                future_refused_count=3,
                last_future_refusal_at=utc_now() - timedelta(hours=2),
                future_refused_since=utc_now() - timedelta(hours=6),
            ),
            make_agent(
                agent_name="lost-long-ago",
                future_refused_count=9,
                last_future_refusal_at=utc_now() - timedelta(hours=25),
            ),
            make_agent(agent_name="never-lost"),
        ]
    )
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    assert resp.text.count("results lost (stamped ahead)") == 1
    assert "3 results lost (stamped ahead)" in resp.text
    assert "min fast" not in resp.text
    badge = resp.text[: resp.text.index("3 results lost (stamped ahead)")]
    assert "bg-red-600/20" in badge[badge.rindex("<span") :]
    tooltip = badge[badge.rindex("<span title=") :]
    assert "more than 5 minutes ahead" in tooltip
    shown = resp.text[resp.text.index("3 results lost (stamped ahead)") :]
    assert (
        shown.split("<", 1)[0]
        .strip()
        .startswith("3 results lost (stamped ahead) since ")
    )


async def test_one_loss_today_after_a_quiet_spell_reads_as_one(
    client: AsyncClient, db: AsyncSession
) -> None:
    """10,000 lost 90 days ago, one today: the badge reads the day's one
    loss, since today, not the lifetime total."""
    agent = make_agent(
        agent_name="edge-lost",
        approval_status="active",
        last_seen=utc_now(),
        future_refused_count=10_000,
        last_future_refusal_at=utc_now() - timedelta(days=90),
        future_refused_since=utc_now() - timedelta(days=91),
    )
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, interval_seconds=60)
    db.add(check)
    await db.flush()
    await CheckResultCoreService.process_agent_report(
        db,
        AgentReportRequest(
            agent_id=agent.id,
            timestamp=utc_now(),
            checks=[
                CheckResultCreate(
                    timestamp=utc_now() + timedelta(minutes=10),
                    success=True,
                    latency_ms=5.0,
                    check_id=str(check.id),
                    display_name="probe",
                    check_type="ping",
                    target="192.0.2.10",
                )
            ],
        ),
        verified_key_hash=None,
    )

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    assert "1 results lost (stamped ahead) since" in resp.text
    assert "10001 results lost" not in resp.text


async def test_a_loss_long_past_shows_no_badge(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Control: 10,000 lost 90 days ago, none since: no badge."""
    db.add(
        make_agent(
            agent_name="edge-lost-long-ago",
            approval_status="active",
            future_refused_count=10_000,
            last_future_refusal_at=utc_now() - timedelta(days=90),
            future_refused_since=utc_now() - timedelta(days=91),
        )
    )
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200
    assert "edge-lost-long-ago" in resp.text
    assert "results lost (stamped ahead)" not in resp.text


async def test_a_cards_version_executed_count_and_last_seen_sit_in_its_header(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Who the agent is and when it last spoke read with its name, above the
    stats and graphs, not at the foot of a tall card."""
    agent = make_agent(
        agent_name="edge-version",
        approval_status="active",
        version="2026.11.0",
        checks_executed_total=4321,
        last_seen=utc_now(),
    )
    db.add(agent)
    await db.flush()

    resp = await client.get("/agents")

    assert resp.status_code == 200, resp.text[:500]
    card = resp.text[resp.text.index("edge-version") :]
    stats = card.index("Success Rate")
    for shown in ("v2026.11.0", "Executed:", "4321", "Last seen:"):
        assert shown in card[:stats], shown
