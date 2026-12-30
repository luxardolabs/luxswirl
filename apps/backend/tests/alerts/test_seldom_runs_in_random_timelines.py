"""A parent and what depends on it, each at an interval of its own, over random
timelines, against the rule worked out run by run: what is held, when an outage is told,
and that each is told once and its end only after it."""

from __future__ import annotations

import json
import random
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple

import pytest
from alerts.test_parent_down_during_the_failures import _played, told
from alerts.test_silence_alerts import _agent, _check
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.parent_outage_core_service import (
    RETURNS_HELD,
    ParentOutageCoreService,
)
from fixtures.alert_scene import Wire, open_wire
from fixtures.factories import make_agent, make_check_result
from fixtures.outbox import deliver_in
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration
ZERO = timedelta()


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


class Ran(NamedTuple):
    """A run of the parent: when it began, whether it passed, and in two attempts."""

    at: datetime
    passed: bool
    retried: bool

    def ends(self, every: int) -> datetime:
        """Half an interval on when it was tried again: its timeout and the wait before
        the retry are a quarter each."""
        return self.at + timedelta(seconds=every / 2 if self.retried else 0)


def _runs(
    chance: random.Random, start: datetime, every: int, last: datetime
) -> list[Ran]:
    """The parent's runs, each of its states kept for a while."""
    runs: list[Ran] = []
    longest = chance.choice([1, 3, 30])
    while (at := start + timedelta(seconds=every * len(runs))) <= last:
        state = chance.choice(["up", "down", "down", "retried"])
        for n in range(chance.randint(1, longest)):
            runs.append(
                Ran(
                    at + timedelta(seconds=every * n),
                    state != "down",
                    state == "retried",
                )
            )
    return [run for run in runs if run.at <= last]


def _returned(runs: Sequence[Ran], every: int) -> list[datetime]:
    return [
        run.ends(every)
        for before, run in zip([None, *runs], runs, strict=False)
        if run.passed and (run.retried or (before is not None and not before.passed))
    ]


def _counted(moments: Sequence[datetime], returned: Sequence[datetime]) -> int:
    return sum(
        any(older < at <= newer for at in returned)
        for older, newer in zip(moments, moments[1:], strict=False)
    )


async def _send(
    db: AsyncSession,
    who: Agent,
    off: timedelta,
    check: Check,
    runs: Sequence[tuple[datetime, bool, int]],
) -> None:
    """A report of an agent whose clock is `off` from the server's."""
    answer = await CheckResultCoreService.process_agent_submission(
        db,
        AgentReportSubmission.model_validate(
            {
                "agent_id": str(who.id),
                "timestamp": (utc_now() + off).isoformat(),
                "stored": False,
                "stored_left": False,
                "checks": [
                    {
                        "timestamp": (at + off).isoformat(),
                        "success": passed,
                        "latency_ms": 0.0 if passed else None,
                        "error": None if passed else "timeout",
                        "metrics": {"attempts": attempts},
                        "check_id": str(check.id),
                        "display_name": check.display_name,
                        "check_type": "ping",
                        "target": "192.0.2.10",
                    }
                    for at, passed, attempts in runs
                ],
            }
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == len(runs), answer
    # Decided in a session of its own, which reads the clock this report has written.
    await db.refresh(who)
    await deliver_in(db)


@pytest.mark.parametrize("seed", range(40))
async def test_checks_at_intervals_of_their_own(
    db: AsyncSession, wire: Wire, seed: int
) -> None:
    chance = random.Random(seed)
    every, seldom = chance.choice(
        [(60, 60), (60, 600), (60, 3600), (300, 60), (300, 7200), (3600, 300)]
        + [(1800, 43200), (43200, 3600), (3600, 86400)]
    )
    needed = chance.choice([1, 1, 2, 3])
    played = await _played(db, wire, needed)
    parent, child = played.checks["parent"], played.checks["child"]
    parent.interval_seconds, child.interval_seconds = every, seldom
    parent.timeout_seconds = min(every // 4, 300)
    parent.retry_interval_seconds = every // 2 - parent.timeout_seconds
    offs = [ZERO, ZERO]
    where = played.scene.agents[0]
    if chance.random() < 0.6:
        where = make_agent()
        db.add(where)
        await db.flush()
        child.agent_id = where.id
        offs = [timedelta(seconds=chance.choice([0, -900, 200])) for _ in range(2)]
    await db.flush()
    # Whether what the parent's run going on said is known as the child's is decided.
    knows = chance.random() < 0.5

    count = 14
    # A little past the start of the parent's run, clear of its end.
    begins = timedelta(seconds=every * 0.3)
    start = utc_now() - timedelta(seconds=seldom * count + every)
    moments = [start + begins + timedelta(seconds=seldom * n) for n in range(count)]
    runs = _runs(chance, start, every, moments[-1])
    fails = [True] * count
    for n in range(count):
        fails[n] = (
            fails[n - 1] if n and chance.random() < 0.85 else chance.random() < 0.8
        )

    info = (seed, every, seldom, needed, knows, offs)
    sent, failed, is_told = 0, [], False
    for n, at in enumerate(moments):
        known = [run for run in runs if (run.at if knows else run.ends(every)) <= at]
        for batch in range(sent, len(known), 2000):
            await _send(
                db,
                played.scene.agents[0],
                offs[0],
                parent,
                [
                    (run.at, run.passed, 2 if run.retried else 1)
                    for run in known[batch : batch + 2000]
                ],
            )
        sent = len(known)
        before = len(wire.got)
        await _send(db, where, offs[1], child, [(at, not fails[n], 1)])
        news = told(wire)[before:]
        if not fails[n]:
            assert news == (["child up"] if is_told else []), (n, info)
            failed, is_told = [], False
            continue
        failed.append(at)
        last = known[-1] if known else None
        if last is not None and at - last.at > timedelta(seconds=3 * every + 60):
            last = None
        held = last is not None and (not last.passed or last.ends(every) > at)
        back = [each for each in _returned(known, every) if each <= at]
        tells = (
            not is_told
            and len(failed) >= needed
            and (not held or _counted(failed, back) >= RETURNS_HELD)
        )
        assert news == (["child down"] if tells else []), (n, held, failed, info)
        is_told = is_told or tells


@pytest.mark.parametrize("seed", range(24))
async def test_an_agents_silence_beside_a_check_at_an_interval_of_its_own(
    db: AsyncSession, seed: int
) -> None:
    chance = random.Random(500 + seed)
    every, heartbeat = chance.choice([10, 60, 300, 1800]), chance.choice([60, 300, 600])
    beat = timedelta(seconds=heartbeat + 60)
    home = await _agent(db)
    silent = utc_now() - beat * 12 - timedelta(seconds=every)
    site = await _agent(db, last_seen=silent, heartbeat_interval=heartbeat)
    link = await _check(
        db,
        home,
        last_result_ago=None,
        interval_seconds=every,
        timeout_seconds=max(every // 4, 1),
        retry_interval_seconds=every // 2 - max(every // 4, 1),
    )
    site.depends_on_check_id = link.id
    await db.flush()
    start = silent - timedelta(seconds=every * 2.5)
    runs = _runs(chance, start, every, silent + beat * 12)
    sent = 0
    for step in range(4, 48):
        now = silent + beat * step / 4 + timedelta(seconds=every * 0.1)
        known = [run for run in runs if run.ends(every) <= now]
        db.add_all(
            make_check_result(
                check_id=link.id,
                agent_id=home.id,
                timestamp=run.at,
                success=run.passed,
                latency_ms=0.0,
                metrics=json.dumps({"attempts": 2 if run.retried else 1}),
            )
            for run in known[sent:]
        )
        await db.flush()
        sent = len(known)
        last = known[-1]
        back = [each for each in _returned(known, every) if each <= now]
        due = [silent + beat * n for n in range((now - silent) // beat + 1)]
        held = not last.passed or any(each > max(now - beat, silent) for each in back)
        expected = held and _counted(due, back) < RETURNS_HELD
        by = await ParentOutageCoreService.of_silence(db, site, now)
        assert (by is not None) == expected, (seed, every, heartbeat, step, last)
