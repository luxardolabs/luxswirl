"""The start schedule under reloads, clock jumps, holds and odd intervals."""

from __future__ import annotations

import random
from uuid import uuid4

import pytest
from app.agent.schedule import CheckSchedule
from test_check_schedule import _Check, _check

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("seed", range(40))
def test_no_check_is_starved(seed: int) -> None:
    """Reloads (each a new list of new objects, in another order, with checks
    added, removed or given another interval) at random moments, at the run
    loop's own pace, with stalls. A check stays due within its interval."""
    rng = random.Random(seed)
    ids = [str(uuid4()) for _ in range(30)]
    intervals = {i: rng.choice([1, 5, 10, 60, 300]) for i in ids}
    live = set(ids[:20])
    since: dict[str, float] = dict.fromkeys(live, 0.0)
    last: dict[str, float] = {}
    checks: list[_Check] = [_check(intervals[i], i) for i in live]
    schedule, now = CheckSchedule(), 0.0
    changed: dict[str, float] = {}
    while now < 1500:
        if rng.random() < 0.05:
            if rng.random() < 0.5:
                extra = rng.choice(ids)
                if extra in live:
                    live.discard(extra)
                    last.pop(extra, None)
                    since.pop(extra)
                else:
                    live.add(extra)
                    since[extra] = now
            if live and rng.random() < 0.3:
                one = rng.choice(sorted(live))
                intervals[one] = rng.choice([1, 5, 10, 60, 300])
                changed[one] = now
            order = sorted(live)
            rng.shuffle(order)
            checks = [_check(intervals[i], i) for i in order]
        stall = rng.random() < 0.01
        for check in schedule.due(checks, now):
            key = str(check.check_id)
            last[key] = now
        gap = 20.0 if stall else max(0.001, min(schedule.seconds_left(now), 0.5))
        for key in live:
            began = max(last.get(key, since[key]), changed.get(key, 0.0), since[key])
            assert now - began <= intervals[key] + 5 + 20.6, (key, now, began)
        now += gap


def test_two_runs_of_a_check_are_an_interval_apart() -> None:
    """At steady state, whatever list object the reload hands over."""
    ids = [str(uuid4()) for _ in range(50)]
    schedule, now, last = CheckSchedule(), 0.0, {}
    while now < 300:
        for check in schedule.due([_check(10, i) for i in ids], now):
            key = str(check.check_id)
            if key in last:
                assert 9.9 <= now - last[key] <= 10.6
            last[key] = now
        now += max(0.001, min(schedule.seconds_left(now), 0.5))
    assert len(last) == 50


def test_a_list_that_names_one_check_twice_runs_it_once_an_interval() -> None:
    key = str(uuid4())
    schedule, now, starts = CheckSchedule(), 100.0, []
    while now < 161:
        starts += [now for _ in schedule.due([_check(10, key), _check(10, key)], now)]
        now += max(0.001, min(schedule.seconds_left(now), 0.5))
    assert len(starts) in (6, 7)
    assert min(b - a for a, b in zip(starts, starts[1:], strict=False)) > 9.9
