"""How a check's failing results are put together into outages.

The database gives runs of failures, each one agent's (`OutageHistoryCRUD.failure_runs`).
A replicate check's agents each speak for themselves, so it is out while any of them
fails; any other check runs in one place at a time, so what ends its outage is a success
wherever it runs, and one that goes on through a move is one.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from app.core.liveness import silent_after
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode, OutageState


def _later(one: datetime | None, other: datetime | None) -> datetime | None:
    """The later of two ends, none being later than any."""
    return None if one is None or other is None else max(one, other)


@dataclass
class OutageSpan:
    """One outage of a check. `until` is how far it reaches: a run that starts by then
    is part of it, and none means that nothing has ended it."""

    check: Check
    started_at: datetime
    last_failed_at: datetime
    failures: int
    ended_at: datetime | None
    until: datetime | None
    # Whose failures, already going on before the window, it began with (None for a check
    # that runs in one place), and each one's first in the window.
    earlier: list[tuple[UUID | None, datetime]] = field(default_factory=list)
    # Another outage of the check came after it.
    followed: bool = False

    @property
    def began_earlier(self) -> bool:
        return bool(self.earlier)

    def holds(self, failed_at: datetime) -> bool:
        """Whether a failure of the check was one of this outage's, whose agent may have
        been deleted since with all that it reported."""
        return self.started_at <= failed_at and (
            self.until is None or failed_at <= self.until
        )

    def join(self, run: OutageSpan) -> None:
        """Take in a run that began before this outage was over."""
        self.last_failed_at = max(self.last_failed_at, run.last_failed_at)
        self.failures += run.failures
        self.earlier += run.earlier
        self.until = _later(self.until, run.until)
        ends = [end for end in (self.ended_at, run.ended_at) if end is not None]
        last = max(ends) if ends and self.until is not None else None
        # An agent that failed on after the last known success never said it was over.
        self.ended_at = last if last and last >= self.last_failed_at else None

    def state(self, up: bool | None) -> OutageState:
        """How it stands now, `up` being the check's health (None: not known)."""
        if self.until is None and up is False:
            return OutageState.ONGOING
        reported_since = self.followed or (self.until is not None and up is not None)
        if self.ended_at is not None or up or reported_since:
            return OutageState.OVER
        return OutageState.UNKNOWN

    def reaches(self, state: OutageState, now: datetime) -> datetime:
        """How far it is known to have lasted, being in `state`: until now, its end, or
        the last failure of one whose agent stopped reporting."""
        until = now if state == OutageState.ONGOING else self.ended_at
        return until or self.last_failed_at


def _span(
    run: Any,
    check: Check,
    next_start: datetime | None,
    now: datetime,
    known_since: datetime | None,
) -> OutageSpan:
    """One agent's run as an outage of its own. A replicate agent's that nothing ended
    goes on only while the agent may still report: one retired or cut off while failing
    left it there, unless it came back failing (`next_start`)."""
    replicate = check.assignment_mode == AssignmentMode.REPLICATE
    until = run.ended_at
    began_earlier = run.began_earlier or (
        known_since is not None and run.started_at <= known_since
    )
    if replicate and until is None:
        silent = silent_after(check.interval_seconds)
        silent += timedelta(seconds=run.behind_seconds or 0)
        if now - run.last_failed_at > silent:
            until = next_start or run.last_failed_at
    return OutageSpan(
        check=check,
        started_at=run.started_at,
        last_failed_at=run.last_failed_at,
        failures=run.failures,
        ended_at=run.ended_at,
        until=until,
        earlier=(
            [(run.agent_id if replicate else None, run.started_at)]
            if began_earlier
            else []
        ),
    )


def going_on_before(
    check: Check, agent_id: UUID | None, failed_at: datetime, since: list[OutageSpan]
) -> list[OutageSpan]:
    """A check's outages `since` the window began, newest first, when one was going on
    before it that nothing has ended: `agent_id` (None for a check that runs in one
    place) last reported a failure, at `failed_at`. All of them are that one."""
    span = OutageSpan(
        check=check,
        started_at=failed_at,
        last_failed_at=failed_at,
        failures=1,
        ended_at=None,
        until=None,
        earlier=[(agent_id, failed_at)],
    )
    for each in reversed(since):
        span.join(each)
        span.started_at = min(span.started_at, each.started_at)
    return [span]


def outage_spans(
    runs: Sequence[Any],
    checks: Mapping[UUID, Check],
    now: datetime,
    known_since: datetime | None = None,
) -> dict[UUID, list[OutageSpan]]:
    """Each check's outages, newest first. When `runs` are all there were since
    `known_since` alone, one that was going on then may have begun earlier than they
    say."""
    ordered = sorted(runs, key=lambda run: run.started_at)
    next_starts: dict[int, datetime] = {}
    following: dict[tuple[UUID, UUID], datetime] = {}
    for place in range(len(ordered) - 1, -1, -1):
        run = ordered[place]
        if (run.check_id, run.agent_id) in following:
            next_starts[place] = following[run.check_id, run.agent_id]
        following[run.check_id, run.agent_id] = run.started_at

    spans: dict[UUID, list[OutageSpan]] = defaultdict(list)
    for place, run in enumerate(ordered):
        check = checks.get(run.check_id)
        if check is None:
            continue
        span = _span(run, check, next_starts.get(place), now, known_since)
        of_check = spans[check.id]
        newest = of_check[0] if of_check else None
        if newest and (newest.until is None or span.started_at <= newest.until):
            newest.join(span)
            continue
        if newest:
            newest.followed = True
        of_check.insert(0, span)
    return spans
