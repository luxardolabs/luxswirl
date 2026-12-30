"""Whether a check above another, or above an agent, holds what would be told of it.

A check's outage is not told while a check above it, at any distance, was down as the
result judged was measured; it is told at the check's next failing result begun after the
one above is back. A run is stamped with its start and reports its last attempt, so one
that passed on a retry was still failing until that attempt: it is back from then on.

An agent has no result to go by: its silence is told once it has had time for a heartbeat
since the check it depends on came back.

A check above that keeps coming back and failing again holds nothing for ever. Once it has
come back before `RETURNS_HELD` results of one run of failures (of an agent, within as many
heartbeats missed), it holds that run no longer.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_config import UNSET_RUNS_AS
from app.core.datetime_utils import utc_now
from app.core.liveness import (
    DEFAULT_CHECK_INTERVAL_SECONDS,
    GRACE_SECONDS,
    heartbeat_interval,
)
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.crud.parent_outage_crud import ParentOutageCRUD, Runner, Standing
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode, CheckType
from app.schemas.check_outage_schema import DownAncestor
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.shared.check_retry import last_attempt_began_by

# In how many of a run's results a check above may have come back since the one before.
RETURNS_HELD = 3
# How far back a run of failures, and what came back during it, is read.
_LOOK_BACK = timedelta(days=1)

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


def _up_from(
    check: Check, ran_at: datetime, latency_ms: float | None, attempts: int | None
) -> datetime:
    """When a run of `check` that passed did so, at the latest."""
    timeout = check.timeout_seconds or int(UNSET_RUNS_AS["timeout_seconds"])
    began = last_attempt_began_by(
        check.interval_seconds or DEFAULT_CHECK_INTERVAL_SECONDS,
        timeout,
        check.retry_interval_seconds,
        attempts or 1,
    )
    return ran_at + timedelta(seconds=began, milliseconds=latency_ms or 0)


def _returned_in(moments: Sequence[datetime], returns: Iterable[datetime]) -> int:
    """In how many of the spans between `moments`, newest first, one of `returns` is."""
    returned = list(returns)
    return sum(
        any(older < at <= newer for at in returned)
        for newer, older in zip(moments, moments[1:], strict=False)
    )


class ParentOutageCoreService:
    """Reads what the checks above another say of its outage, or of an agent's."""

    @staticmethod
    async def of_result(
        db: AsyncSession, check: Check, result: CheckResult, ends_run: EndsRun = _passed
    ) -> DownAncestor | None:
        """The check that holds what `result` would tell of `check`: of those above it
        that do, the furthest up, the likeliest cause; None when none does.

        One that is disabled, or has no result recent enough to `result`, holds nothing,
        and hides none above it. `ends_run` says which runs of `check` end the run of
        failures the alert goes by. At most eight statements, however long the chain.
        """
        if check.depends_on_check_id is None:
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
        holders = [
            _Holder(each, standing, is_back=late)
            for each in above
            for standing in standings.get(each.id, ())
            if (late := ParentOutageCoreService._still_failing(each, standing))
            or ParentOutageCoreService._down(standing)
        ]

        async def moments() -> list[timedelta]:
            ages = [timedelta()]
            for at, passed, latency_ms in await ParentOutageCRUD.runs_before(
                db, check.id, result.agent_id, result.timestamp, _LOOK_BACK
            ):
                if ends_run(passed, latency_ms):
                    break
                ages.append(result.timestamp - at)
            return ages

        returns = await ParentOutageCoreService._returns(db, holders)
        ages: list[timedelta] | None = None
        kept: list[_Holder] = []
        for holder in holders:
            at = holder.standing.at
            back = [when for when in returns[_key(holder)] if when <= at]
            # post-db-filter: when each passed is worked out from its attempts
            if len(back) >= RETURNS_HELD:
                ages = ages or await moments()
                if _returned_in([at - age for age in ages], back) >= RETURNS_HELD:
                    continue
            kept.append(holder)
        return ParentOutageCoreService._furthest(above, kept)

    @staticmethod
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
        asked = [
            _Holder(each, standing, is_back=not ParentOutageCoreService._down(standing))
            for each in above
            for standing in standings.get(each.id, ())
        ]
        returns = await ParentOutageCoreService._returns(db, asked)
        silent_for = now - agent.last_seen
        beat = timedelta(seconds=heartbeat_interval(agent) + GRACE_SECONDS)
        # When each heartbeat missed was due, newest first, back to the last one had.
        due = [
            silent_for - beat * n
            for n in range(silent_for // beat, -1, -1)
            if silent_for - beat * n <= _LOOK_BACK
        ]
        kept: list[_Holder] = []
        for holder in asked:
            at = holder.standing.at
            back = [
                when for when in returns[_key(holder)] if at - silent_for < when <= at
            ]
            if holder.is_back and not any(when + beat > at for when in back):
                continue
            if _returned_in([at - age for age in due], back) < RETURNS_HELD:
                kept.append(holder)
        return ParentOutageCoreService._furthest(above, kept)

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
        found: dict[UUID, list[Standing]] = defaultdict(list)
        for standing in await ParentOutageCRUD.standings(
            db,
            [
                Runner(check_id, who, own[1], own_clock=True, is_now=False)
                if own is not None and who == own[0]
                else Runner(
                    check_id, who, min(at, now), own_clock=False, is_now=at >= now
                )
                for check_id, agents in running.items()
                for who in [*agents, *placement.stand_ins.get(check_id, ())]
                if who != leave_out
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

    @staticmethod
    async def _returns(
        db: AsyncSession, holders: Sequence[_Holder]
    ) -> dict[tuple[UUID, UUID], list[datetime]]:
        """When each of `holders` came back in the last day, by its agent's clock."""
        checks = {holder.check.id: holder.check for holder in holders}
        came_back: dict[tuple[UUID, UUID], list[datetime]] = defaultdict(list)
        for each in await ParentOutageCRUD.returns(
            db,
            [
                Runner(
                    holder.check.id,
                    holder.standing.agent_id,
                    holder.standing.at,
                    own_clock=True,
                    is_now=False,
                )
                for holder in holders
            ],
            _LOOK_BACK,
        ):
            came_back[each.check_id, each.agent_id].append(
                _up_from(
                    checks[each.check_id], each.ran_at, each.latency_ms, each.attempts
                )
            )
        return came_back


def _key(holder: _Holder) -> tuple[UUID, UUID]:
    return holder.check.id, holder.standing.agent_id


def _ran_at(standing: Standing) -> datetime:
    return standing.ran_at or standing.at
