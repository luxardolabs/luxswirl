"""Three questions about an outage's start, each answered by itself: whether it is known
to be the first failure there was, whether the outage began after some moment, and whether
an old notification is about it."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.crud.timescale_crud import TimescaleCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from app.schemas.recurring_outage_schema import RecurringOutagesQuery
from app.services.core.recurring_outage_core_service import RecurringOutageCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_check,
    make_check_result,
    make_notification_log,
    make_notification_provider,
)
from fixtures.outages import MINUTE, admin_api, keep_results_for
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def _ran(check: Check, agent: Agent, at: datetime, up: bool) -> Any:
    return make_check_result(
        check_id=check.id, agent_id=agent.id, timestamp=at, success=up
    )


async def _old_agents(db: AsyncSession, count: int) -> list[Agent]:
    old = utc_now() - 200 * DAY
    agents = [make_agent(created_at=old, first_seen=old) for _ in range(count)]
    db.add_all(agents)
    await db.flush()
    return agents


async def _listed(db: AsyncSession, hours: int) -> list[dict[str, Any]]:
    async with admin_api(db) as api:
        found: list[dict[str, Any]] = (await api.get("checks/outages", hours=hours))[
            "outages"
        ]
    return found


# ── Whether it began after a moment ───────────────────────────────────────────


async def _joined(
    db: AsyncSession, *, kept: int = 30, new_agent: bool = False, earlier: bool = True
) -> tuple[Check, datetime, datetime]:
    """A replicate check that one agent runs, with an `earlier` outage of two hours five
    days ago. Another agent was given it two hours ago and fails from its first run. The
    check, when the earlier outage began, and when today's did."""
    one, two = await _old_agents(db, 2)
    now = utc_now()
    if new_agent:
        two.created_at = two.first_seen = now - 3 * HOUR
    check = make_check(
        agent_id=one.id,
        interval_seconds=1800,
        created_at=now - 100 * DAY,
        assignment_mode="replicate",
        agent_selector={"agent_ids": [one.agent_name, two.agent_name]},
    )
    other = make_check(agent_id=one.id, interval_seconds=86_400)
    db.add_all([check, other])
    await db.flush()
    last = now - timedelta(seconds=7)
    first, second = last - 5 * DAY, now - 2 * HOUR
    db.add_all(
        [
            *(
                _ran(
                    check,
                    one,
                    last - n * HOUR / 2,
                    not (earlier and 0 <= 5 * 48 - n <= 3),
                )
                for n in range(20 * 48)
            ),
            *(_ran(check, two, second + n * HOUR / 2, False) for n in range(4)),
            *(_ran(other, one, now - (n + 0.5) * DAY, True) for n in range(kept)),
        ]
    )
    await db.flush()
    return check, first, second


async def _named(db: AsyncSession, check: Check, then: datetime) -> None:
    db.add(
        OutageAcknowledgement(
            check_id=check.id,
            failed_at=then,
            acknowledged_at=then,
            acknowledged_by="alice",
        )
    )
    await db.flush()


SCENES = [
    pytest.param({}, id="start_not_known"),
    pytest.param({"new_agent": True}, id="known_by_a_new_agent"),
    pytest.param({"kept": 90}, id="known_by_a_long_silence"),
]


@pytest.mark.parametrize("scene", SCENES)
async def test_a_name_stays_with_the_outage_that_is_over(
    db: AsyncSession, scene: dict[str, Any]
) -> None:
    """In every list, for the next who says "I'm on it", and when it is taken back."""
    check, first, second = await _joined(db, **scene)
    await _named(db, check, first + HOUR)
    said = {
        (hours, each["state"]): (each["acknowledgement"] or {}).get("acknowledged_by")
        for hours in (24, 168)
        for each in await _listed(db, hours)
    }
    assert said == {
        (24, "ongoing"): None,
        (168, "ongoing"): None,
        (168, "over"): "alice",
    }
    path = f"checks/{check.id}/outages/acknowledgement"
    began = {"started_at": second.isoformat()}
    async with admin_api(db) as api:
        gone = await api.send("DELETE", path, params=began)
        left = await db.scalar(select(func.count()).select_from(OutageAcknowledgement))
        taken = await api.send("POST", path, json=began)
    assert (gone.status_code, left) == (204, 1)
    assert taken.json()["data"]["acknowledged_by"] != "alice"


@pytest.mark.parametrize("earlier", [True, False])
async def test_a_name_from_before_the_results_kept_goes_by_what_came_since(
    db: AsyncSession, earlier: bool
) -> None:
    """The check had another outage since: it is not today's. With none, nothing says
    so, and the name is not lost. Every list says the same."""
    check, _, _ = await _joined(db, earlier=earlier)
    await _named(db, check, utc_now() - 45 * DAY)
    for hours in (24, 168):
        (today,) = [e for e in await _listed(db, hours) if e["state"] == "ongoing"]
        assert (today["acknowledgement"] is None) is earlier, hours


# ── Whether an old notification is about it ───────────────────────────────────


async def _notified(
    db: AsyncSession, check: Check, told: Sequence[tuple[int, bool]]
) -> None:
    """One notification each so many days ago, of the check being up or down."""
    alert, provider = make_alert(), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    for days, up in told:
        at = utc_now() - days * DAY
        db.add(
            make_notification_log(
                alert_id=alert.id,
                notification_provider_id=provider.id,
                check_result_id=None,
                check_result_timestamp=at,
                check_id=check.id,
                check_success=up,
                sent_at=at,
                notification_hash="status:up" if up else "status:down",
                reached=True,
            )
        )
    await db.flush()


@pytest.mark.parametrize("hours", [24, 168])
@pytest.mark.parametrize(
    ("earlier", "told"),
    [
        (True, [(45, False), (44, True)]),
        (True, [(45, False)]),
        (False, [(45, False), (44, True)]),
    ],
    ids=["both", "another_outage_since", "a_recovery_since"],
)
async def test_an_old_notification_moves_no_outage_past_a_time_it_was_up(
    db: AsyncSession, earlier: bool, told: list[tuple[int, bool]], hours: int
) -> None:
    check, _, second = await _joined(db, earlier=earlier)
    await _notified(db, check, told)
    (today,) = [e for e in await _listed(db, hours) if e["state"] == "ongoing"]
    assert datetime.fromisoformat(today["started_at"]) == second
    assert not today["told"]
    assert not today["start_known"]


async def test_a_notification_since_the_last_recovery_dates_the_outage(
    db: AsyncSession,
) -> None:
    """Down, up, and down again before the oldest result kept, and nothing since says
    that it was over."""
    check, _, _ = await _joined(db, earlier=False)
    await _notified(db, check, [(47, False), (46, True), (45, False)])
    (today,) = await _listed(db, 24)
    began = datetime.fromisoformat(today["started_at"])
    assert abs(utc_now() - began - 45 * DAY) < MINUTE
    assert today["told"]


# ── Whether its start is known ────────────────────────────────────────────────


@pytest.mark.parametrize("case", ["in_turn", "alone", "moved"])
async def test_a_success_dates_a_start_only_where_it_would_have_ended_the_outage(
    db: AsyncSession, case: str
) -> None:
    """Retention cuts an outage of one agent. Another ran `in_turn` with it, and passed,
    until the check was given to the first alone. Or the check ran at the other for hours
    and `moved` to the first, where it failed: that is known to be its start."""
    one, two = await _old_agents(db, 2)
    now = utc_now()
    check = make_check(
        agent_id=one.id, interval_seconds=1800, created_at=now - 100 * DAY
    )
    db.add(check)
    await db.flush()
    at = now.replace(hour=0, minute=0, second=0, microsecond=0) - 9 * DAY + 20 * MINUTE
    moved_at = now - 6 * DAY
    while at < now:
        if case == "moved":
            up = at < moved_at
            db.add(_ran(check, two if up else one, at, up))
        else:
            db.add(_ran(check, one, at, False))
        if case == "in_turn" and at < now - 3 * DAY:
            db.add(_ran(check, two, at - 15 * MINUTE, True))
        at += HOUR / 2
    await db.flush()
    await keep_results_for(db, 7)
    said = set()
    for hours in (24, 72, 168):
        (each,) = await _listed(db, hours)
        said.add((each["started_at"], each["start_known"]))
    ((_, start_known),) = said
    assert start_known is (case == "moved")


@pytest.mark.parametrize("stray", [True, False])
async def test_a_result_with_a_very_old_stamp_says_nothing_of_the_others(
    db: AsyncSession, stray: bool
) -> None:
    """Results are kept for seven days, but for one another check's agent sent since."""
    agent, pi = await _old_agents(db, 2)
    now = utc_now()
    check = make_check(
        agent_id=agent.id, interval_seconds=1800, created_at=now - 100 * DAY
    )
    other = make_check(agent_id=pi.id)
    db.add_all([check, other])
    await db.flush()
    db.add_all(_ran(check, agent, now - n * HOUR / 2, False) for n in range(20 * 48))
    await db.flush()
    await TimescaleCRUD.remove_retention_policy(db, "check_results")
    await TimescaleCRUD.add_retention_policy(db, "check_results", 7)
    await keep_results_for(db, 7)
    if stray:
        db.add(_ran(other, pi, now - 400 * DAY, True))
        await db.flush()
    (each,) = [e for e in await _listed(db, 24) if e["check_id"] == str(check.id)]
    assert not each["start_known"]


# ── What a schedule asks of them ──────────────────────────────────────────────


async def test_a_flapping_fleet_is_asked_about_once_an_agent(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two replicate checks flap at five agents, each half an hour, and a third fails
    each midnight: that one is named, for a question about the first outage of each
    agent and not about each of thousands."""
    agents = await _old_agents(db, 5)
    now = utc_now()
    checks = [
        make_check(
            agent_id=agents[0].id,
            interval_seconds=300,
            created_at=now - 200 * DAY,
            assignment_mode="replicate",
            agent_selector={"agent_ids": [each.agent_name for each in agents]},
        )
        for _ in range(3)
    ]
    db.add_all(checks)
    await db.flush()
    base = now.replace(hour=0, minute=0, second=0, microsecond=0) - 9 * DAY
    await db.execute(
        text(
            "INSERT INTO check_results "
            "(id, check_id, agent_id, timestamp, success, latency_ms) "
            "SELECT gen_random_uuid(), c.id, a.id, "
            "  CAST(:base AS timestamptz) + make_interval(mins => 5 * i, "
            "    secs => 40 * a.n + 2 * c.n), "
            "  CASE WHEN c.n = 3 THEN i % 288 <> 0 ELSE i % 6 <> a.n END, 5 "
            "FROM unnest(CAST(:ids AS uuid[])) WITH ORDINALITY AS c(id, n), "
            "  unnest(CAST(:agents AS uuid[])) WITH ORDINALITY AS a(id, n), "
            "  generate_series(0, :runs) AS i"
        ),
        {
            "base": base,
            "ids": [each.id for each in checks],
            "agents": [each.id for each in agents],
            "runs": (now - base) // (5 * MINUTE) - 1,
        },
    )
    ask = OutageHistoryCRUD.passed_between
    sizes = []

    async def counted(session: AsyncSession, asked: Any) -> Any:
        sizes.append(len(asked))
        return await ask(session, asked)

    monkeypatch.setattr(OutageHistoryCRUD, "passed_between", counted)
    said = await RecurringOutageCoreService.find(
        db, RecurringOutagesQuery(days=7, time_zone="UTC")
    )
    assert [each.check_id for each in said.checks] == [checks[2].id]
    assert len(sizes) == 1
    assert sizes[0] <= len(checks) * len(agents)
