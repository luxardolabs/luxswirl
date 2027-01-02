"""Whether a check above another, or above an agent, holds what would be told of it.

A check's outage is not told while a check above it, at any distance, was down as the
result judged was measured; it is told at the check's next failing result begun after the
one above is back. A run is stamped with its start and reports its last attempt, so one
that passed on a retry was still failing until that attempt: it is back from then on.

An agent has no result to go by: its silence is told once it has had time for a heartbeat
since the check it depends on came back.

A heartbeat's missed call has no measurement either: it is held when a check above was
down at any moment from when the call was due to when it was found missing. A job that
would have run, or called, while its host was down does so no later, so the host being
back by the deadline changes nothing. The next call that is missed with the host up all
that time is told, and what the job itself says, that it failed, is never held.

A check above that keeps coming back and failing again holds nothing for ever. Once it has
come back before `RETURNS_HELD` results of one run of failures (of an agent, within as many
heartbeats missed), it holds that run no longer, however far apart the runs of either are.
Of a longer run of failures the newest `_FAILURES_READ` are looked at, or, where the
checks above ran more than `_RUNS_READ` times since those, as many as they did not, and
the newest `_FAILURES_LEAST` at the least: three returns, each up to three failures apart,
are among them.
"""

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_config import UNSET_RUNS_AS
from app.core.datetime_utils import utc_now
from app.core.liveness import (
    DEFAULT_CHECK_INTERVAL_SECONDS,
    GRACE_SECONDS,
    heartbeat_interval,
    silent_after,
)
from app.core.missed_call import missed_call_due
from app.core.telemetry import spanned
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.crud.parent_outage_crud import (
    Failing,
    ParentOutageCRUD,
    Results,
    Runner,
    Standing,
)
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode, CheckType
from app.schemas.check_outage_schema import DownAncestor
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.shared.check_retry import last_attempt_began_by

# In how many of a run's results a check above may have come back since the one before.
RETURNS_HELD = 3
# How many failures of one run are looked at: enough for a check above that is down for
# many of them at a time.
_FAILURES_READ = 200
# How many runs of the checks above, all together, are gone through for them: a tenth of a
# second or two. A daily check's 200 failures span more of them than a decision has time
# for (90 days of a check run each 10 seconds are 777,600).
_RUNS_READ = 100_000
_FAILURES_LEAST = 10
# Of them, those since which a run of a check above is asked whether it took a retry: that
# is read from its metrics, which can be long. One that holds by its retries alone does
# so at each failure.
_RETRIES_READ = 10

# Whether a run (passed, latency in ms) ends the run of failures an alert goes by.
type EndsRun = Callable[[bool, float | None], bool]


@dataclass(frozen=True, slots=True)
class _Holder:
    """A check above on an agent that runs it, where it was not up at the moment."""

    check: Check
    standing: Standing
    # Up since: only just, or not yet when the moment was.
    is_back: bool


def _passed(passed: bool, _latency_ms: float | None) -> bool:
    return passed


def _interval(check: Check) -> int:
    return check.interval_seconds or DEFAULT_CHECK_INTERVAL_SECONDS


def _timeout(check: Check) -> int:
    return check.timeout_seconds or int(UNSET_RUNS_AS["timeout_seconds"])


def _up_from(
    check: Check, ran_at: datetime, latency_ms: float | None, attempts: int | None
) -> datetime:
    """When a run of `check` that passed did so, at the latest."""
    began = last_attempt_began_by(
        _interval(check),
        _timeout(check),
        check.retry_interval_seconds,
        attempts or 1,
    )
    return ran_at + timedelta(seconds=began, milliseconds=latency_ms or 0)


def _key(holder: _Holder) -> tuple[UUID, UUID]:
    return holder.check.id, holder.standing.agent_id


def _failing(
    holder: _Holder,
    newest: datetime,
    oldest: datetime,
    retries_since: datetime,
    stood_at: datetime,
) -> Failing:
    """A run of failures from `oldest` to `newest`, as `holder`, which stood as it did
    at `stood_at`, is asked about it."""
    ahead = holder.standing.at - stood_at
    lasts = timedelta(seconds=_interval(holder.check))
    return Failing(
        *_key(holder),
        newest=newest + ahead,
        oldest=oldest + ahead,
        # A run that was going on by then began before.
        retries_since=retries_since + ahead - lasts,
        ahead=ahead,
        attempt_seconds=_timeout(holder.check) + holder.check.retry_interval_seconds,
        run_seconds=_interval(holder.check),
    )


class ParentOutageCoreService:
    """Reads what the checks above another say of its outage, or of an agent's."""

    @staticmethod
    @spanned()
    async def of_result(
        db: AsyncSession, check: Check, result: CheckResult, ends_run: EndsRun = _passed
    ) -> DownAncestor | None:
        """The check that holds what `result` would tell of `check`: of those above it
        that do, the furthest up, the likeliest cause; None when none does.

        One that is disabled, or has no result recent enough to `result`, holds nothing,
        and hides none above it. `ends_run` says which runs of `check` end the run of
        failures the alert goes by. At most eleven statements, however long the chain, but
        for a check with fewer results than are asked for: then two more.
        """
        if check.depends_on_check_id is None:
            return None
        due_at = None
        if check.check_type == CheckType.HEARTBEAT:
            due_at = missed_call_due(result.get_metrics())
            if due_at is None:
                return None
        above = await CheckDependencyCRUD.ancestors(db, check.id)
        ahead = timedelta(
            seconds=(result.agent.clock_ahead_seconds or 0)
            - (result.agent.clock_behind_seconds or 0)
        )
        standings = await ParentOutageCoreService._standings(
            db,
            above,
            result.timestamp - ahead,
            own=(result.agent_id, result.timestamp),
        )
        if due_at is None:
            holders = [
                _Holder(each, standing, is_back=late)
                for each in above
                for standing in standings.get(each.id, ())
                if (late := ParentOutageCoreService._still_failing(each, standing))
                or ParentOutageCoreService._down(standing)
            ]
        else:
            holders = await ParentOutageCoreService._down_since(
                db, above, standings, due_at, result.timestamp
            )
        down = ParentOutageCoreService._furthest(
            above,
            await ParentOutageCoreService._without_returned(
                db, holders, check, result, ends_run
            ),
        )
        if down is None or due_at is None:
            return down
        return replace(down, of_missed_call=True)

    @staticmethod
    @spanned()
    async def _down_since(
        db: AsyncSession,
        above: Sequence[Check],
        standings: Mapping[UUID, Sequence[Standing]],
        since: datetime,
        at: datetime,
    ) -> list[_Holder]:
        """Those of `above` that were down at any moment from `since` to `at`. What came
        after the run that followed `at` is not asked: the call was missed by then."""
        stood = [
            _Holder(
                each,
                standing,
                is_back=False not in (standing.passed, standing.next_passed)
                and not ParentOutageCoreService._still_failing(each, standing),
            )
            for each in above
            for standing in standings.get(each.id, ())
        ]
        return await ParentOutageCoreService._still_or_back_since(db, stood, since, at)

    @staticmethod
    @spanned()
    async def _still_or_back_since(
        db: AsyncSession, stood: Sequence[_Holder], since: datetime, now: datetime
    ) -> list[_Holder]:
        """Those of `stood` that are down, or came back between `since` and `now`."""
        if since >= now:
            return [holder for holder in stood if not holder.is_back]
        just_back = await ParentOutageCRUD.returns_counted(
            db,
            [
                _failing(holder, now, since, since, now)
                for holder in stood
                if holder.is_back
            ],
            now - since,
            1,
        )
        return [
            holder for holder in stood if not holder.is_back or just_back[_key(holder)]
        ]

    @staticmethod
    @spanned()
    async def _without_returned(
        db: AsyncSession,
        holders: list[_Holder],
        check: Check,
        result: CheckResult,
        ends_run: EndsRun,
    ) -> list[_Holder]:
        """`holders` but those that came back before `RETURNS_HELD` results of the run
        of failures `result` is the newest of. A run too short for that, as most that a
        parent holds are, costs one small read."""
        if not holders:
            return []
        results = Results(check.id, result.agent_id)
        failed: list[datetime] = []
        for most in (RETURNS_HELD, _FAILURES_READ):
            failed = await ParentOutageCoreService._failures(
                db, results, result.timestamp, ends_run, most, _interval(check)
            )
            if len(failed) <= RETURNS_HELD:
                return holders
        return await ParentOutageCoreService._not_returned(
            db,
            holders,
            results,
            newest=result.timestamp,
            oldest=ParentOutageCoreService._oldest_read(holders, failed),
            retries_since=failed[min(_RETRIES_READ, len(failed)) - 1],
        )

    @staticmethod
    def _oldest_read(
        holders: Sequence[_Holder], failed: Sequence[datetime]
    ) -> datetime:
        """The oldest of the failures `failed`, newest first, that the runs of `holders`
        are read back to."""
        a_second = sum(1 / _interval(holder.check) for holder in holders)
        since = failed[0] - timedelta(seconds=_RUNS_READ / a_second)
        near = sum(each >= since for each in failed)
        return failed[min(max(near, _FAILURES_LEAST), len(failed)) - 1]

    @staticmethod
    @spanned()
    async def _failures(
        db: AsyncSession,
        results: Results,
        at: datetime,
        ends_run: EndsRun,
        most: int,
        interval_seconds: int,
    ) -> list[datetime]:
        """When the check failed in the run of failures the one at `at` is the newest of,
        newest first: that one and `most` before it at most."""
        failed = [at]
        # First where they are if it ran on time, then wherever they are.
        for within in (timedelta(seconds=2 * interval_seconds * (most + 1)), None):
            failed = [at]
            read = await ParentOutageCRUD.results_before(
                db, results, at, most, within=within
            )
            for ran_at, passed, latency_ms in read:
                if ends_run(passed, latency_ms):
                    return failed
                failed.append(ran_at)
            if len(failed) > most:
                break
        return failed

    @staticmethod
    @spanned()
    async def _not_returned(
        db: AsyncSession,
        holders: list[_Holder],
        moments: Results | timedelta,
        *,
        newest: datetime,
        oldest: datetime,
        retries_since: datetime,
        now: datetime | None = None,
    ) -> list[_Holder]:
        """`holders` but those that came back between `RETURNS_HELD` of the `moments`
        from `oldest` to `newest`; each stood as it is said to at `now`, or `newest`."""
        failing = [
            _failing(holder, newest, oldest, retries_since, now or newest)
            for holder in holders
        ]
        returns = await ParentOutageCRUD.returns_counted(
            db, failing, moments, RETURNS_HELD
        )
        return [holder for holder in holders if returns[_key(holder)] < RETURNS_HELD]

    @staticmethod
    @spanned()
    async def of_silence(
        db: AsyncSession, agent: Agent, now: datetime
    ) -> DownAncestor | None:
        """The check that holds the silence of `agent`: the one it depends on, or one
        above that, down now or back for less than the agent has to heartbeat in. What
        the agent itself says of one says nothing of its silence."""
        if agent.depends_on_check_id is None:
            return None
        above = await CheckDependencyCRUD.with_ancestors(db, agent.depends_on_check_id)
        standings = await ParentOutageCoreService._standings(
            db, above, now, leave_out=agent.id
        )
        beat = timedelta(seconds=heartbeat_interval(agent) + GRACE_SECONDS)
        holders = [
            _Holder(each, standing, is_back=not ParentOutageCoreService._down(standing))
            for each in above
            for standing in standings.get(each.id, ())
        ]
        holders = await ParentOutageCoreService._still_or_back_since(
            db, holders, max(now - beat, agent.last_seen), now
        )
        # When each heartbeat missed was due, from the last one had.
        missed = (now - agent.last_seen) // beat
        if holders and missed >= RETURNS_HELD:
            newest = agent.last_seen + beat * missed
            holders = await ParentOutageCoreService._not_returned(
                db,
                holders,
                beat,
                newest=newest,
                oldest=newest - beat * min(missed, _FAILURES_READ),
                retries_since=newest - beat * min(missed, _RETRIES_READ),
                now=now,
            )
        return ParentOutageCoreService._furthest(above, holders)

    @staticmethod
    def _down(standing: Standing) -> bool:
        """Whether the check was down there, or is known to have been found so since:
        its failure and what it caused are seen in any order."""
        return False in (
            standing.passed,
            standing.next_passed,
            standing.newest_passed,
        )

    @staticmethod
    def _still_failing(check: Check, standing: Standing) -> bool:
        """Whether the run going on at the moment failed until later: it passed on a
        retry."""
        return (
            bool(standing.passed)
            and standing.ran_at is not None
            and (standing.attempts or 1) > 1
            and _up_from(check, standing.ran_at, standing.latency_ms, standing.attempts)
            > standing.at
        )

    @staticmethod
    def _furthest(
        above: Sequence[Check], holders: Sequence[_Holder]
    ) -> DownAncestor | None:
        if not holders:
            return None
        last = holders[-1]
        is_back = all(
            holder.is_back for holder in holders if holder.check is last.check
        )
        return DownAncestor(last.check, through=above[0], is_back=is_back)

    @staticmethod
    @spanned()
    async def _standings(
        db: AsyncSession,
        above: Sequence[Check],
        at: datetime,
        *,
        own: tuple[UUID, datetime] | None = None,
        leave_out: UUID | None = None,
    ) -> dict[UUID, list[Standing]]:
        """How each of `above` stood at `at`, now at the latest, on each agent that runs
        it now; where a distribute check's agent has no result, as its pool's newest
        says. `own` is an agent and the moment by its own clock."""
        now = utc_now()
        placement = await AgentAssignmentCoreService.placement(
            db, [check.id for check in above]
        )
        running = {
            check.id: [check.agent_id]
            if check.assignment_mode == AssignmentMode.MANUAL
            else placement.get(check.id, [])
            for check in above
            if check.check_type != CheckType.HEARTBEAT
        }
        asked = [
            (check, who)
            for check in above
            if check.enabled and check.id in running
            for who in [*running[check.id], *placement.stand_ins.get(check.id, ())]
            if who != leave_out
        ]
        own_agent, own_at = own or (None, now)
        ahead = await ParentOutageCRUD.clocks_ahead(
            db, {who for _, who in asked if who != own_agent}
        )
        found: dict[UUID, list[Standing]] = defaultdict(list)
        for standing in await ParentOutageCRUD.standings(
            db,
            [
                Runner(
                    check.id,
                    who,
                    own_at
                    if who == own_agent
                    else min(at, now) + ahead.get(who, timedelta()),
                    silent=silent_after(check.interval_seconds),
                    is_now=who != own_agent and at >= now,
                )
                for check, who in asked
            ],
        ):
            found[standing.check_id].append(standing)
        for check in above:
            if check.check_type != CheckType.HEARTBEAT or not check.enabled:
                continue
            # Its last call stands until the next is due. No write puts one here.
            called = await HeartbeatCRUD.get(db, check.id)
            if called is not None and called.last_success is not None:
                said_so = called.last_success
                found[check.id] = [
                    Standing(
                        check.id,
                        check.agent_id,
                        min(at, now),
                        said_so,
                        called.last_result_at,
                        None,
                        None,
                        None,
                        None,
                    )
                ]
        for check_id, standings in found.items():
            speaking = [
                each
                for each in standings
                if each.agent_id in running.get(check_id, [each.agent_id])
            ]
            if not speaking:
                said = [each for each in standings if each.ran_at is not None]
                speaking = sorted(said, key=lambda each: each.at - _ran_at(each))[:1]
            found[check_id] = speaking
        return found


def _ran_at(standing: Standing) -> datetime:
    return standing.ran_at or standing.at
