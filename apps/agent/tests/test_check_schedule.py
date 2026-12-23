"""When each check runs: spread at the start, then evenly at its own phase."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from app.agent.schedule import CheckSchedule
from app.checks.base import BaseCheck

pytestmark = pytest.mark.unit


class _Check(BaseCheck):
    async def run(self) -> dict[str, Any]:
        return self.create_result(success=True)


def _check(interval: Any = 60, check_id: str | None = None) -> _Check:
    return _Check(
        {
            "check_id": check_id or str(uuid4()),
            "name": "c",
            "check_type": "ping",
            "target": "192.0.2.10",
            "interval": interval,
        }
    )


def _play(
    schedule: CheckSchedule, checks: list[_Check], start: float, seconds: float
) -> dict[str, list[float]]:
    """When each check starts, as the run loop drives the schedule."""
    starts: dict[str, list[float]] = {str(c.check_id): [] for c in checks}
    now = start
    while now < start + seconds:
        for check in schedule.due(checks, now):
            starts[str(check.check_id)].append(now)
        now += max(0.001, min(schedule.seconds_left(now), 0.5))
    return starts


def test_checks_due_together_start_one_after_another() -> None:
    checks = [_check() for _ in range(110)]
    first = [times[0] for times in _play(CheckSchedule(), checks, 1000, 10).values()]

    gaps = [b - a for a, b in zip(first, first[1:], strict=False)]
    assert first[0] == 1000
    assert max(first) - 1000 < 5  # every first result within seconds
    assert min(gaps) > 0.04, "two checks started together"


@pytest.mark.parametrize(("interval", "window"), [(1, 0.1), (10, 1), (3600, 5)])
def test_a_first_run_waits_a_small_share_of_the_interval_at_most(
    interval: float, window: float
) -> None:
    checks = [_check(interval) for _ in range(20)]
    first = [t[0] for t in _play(CheckSchedule(), checks, 0, 6).values()]
    assert max(first) < window


def test_a_check_keeps_its_interval_even() -> None:
    checks = [_check(1), _check(7), _check(60)]
    starts = _play(CheckSchedule(), checks, 0, 200)
    for check in checks:
        times = starts[str(check.check_id)]
        interval = check.config["interval"]
        for n, at in enumerate(times):
            assert at == pytest.approx(times[0] + n * interval, abs=0.01)
        assert len(times) >= 199 // interval


def test_a_reload_moves_only_what_it_changed() -> None:
    schedule = CheckSchedule()
    ids = [str(uuid4()) for _ in range(4)]
    before = [_check(60, i) for i in ids]
    starts = _play(schedule, before, 0, 30)

    # The same checks as a reload builds them: one gone, one faster, one new.
    new = _check(60)
    after = [_check(60, ids[0]), _check(60, ids[1]), _check(40, ids[2]), new]
    later = _play(schedule, after, 30, 60)

    for kept in ids[:2]:
        assert later[kept][0] == pytest.approx(starts[kept][0] + 60, abs=0.01)
    assert later[ids[2]][0] == pytest.approx(starts[ids[2]][0] + 40, abs=0.01)
    assert later[str(new.check_id)][0] == 30  # a check just made runs at once


def test_checks_made_faster_together_do_not_start_together() -> None:
    schedule = CheckSchedule()
    ids = [str(uuid4()) for _ in range(50)]
    _play(schedule, [_check(3600, i) for i in ids], 0, 600)
    later = _play(schedule, [_check(60, i) for i in ids], 600, 10)
    first = sorted(times[0] for times in later.values())
    assert min(b - a for a, b in zip(first, first[1:], strict=False)) > 0.05
    assert first[-1] < 605


def test_a_run_missed_is_skipped_not_made_up() -> None:
    schedule = CheckSchedule()
    check = _check(10)
    assert schedule.due([check], 0) == [check]
    # The agent was stopped for 35 s: one run, and the next on its own phase.
    assert schedule.due([check], 35) == [check]
    assert schedule.due([check], 35) == []
    assert schedule.seconds_left(35) == pytest.approx(5)


def test_a_check_dropped_and_served_again_is_scheduled_afresh() -> None:
    schedule = CheckSchedule()
    check = _check(3600)
    schedule.due([check], 0)
    assert schedule.due([], 10) == []
    assert schedule.due([check], 20) == [check]


@pytest.mark.parametrize("interval", [None, "soon", 0, -5, float("nan")])
def test_an_interval_that_cannot_be_read_is_sixty_seconds_and_said_once(
    interval: Any, caplog: pytest.LogCaptureFixture
) -> None:
    schedule = CheckSchedule()
    check = _check(interval)
    assert schedule.due([check], 0) == [check]
    assert schedule.due([check], 59) == []
    assert schedule.due([check], 60) == [check]
    assert caplog.text.count("no usable interval") == 1
