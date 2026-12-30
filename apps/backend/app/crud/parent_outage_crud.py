"""How the checks above another, or above an agent, stood at one moment.

A result is dated by its agent's clock, so a moment is read as that agent's clock showed
it: moved by how far the clock runs behind or ahead of the server's, or not at all for
the agent whose own result the moment is.
"""

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    Uuid,
    and_,
    case,
    cast,
    column,
    func,
    literal,
    or_,
    select,
    true,
    values,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.selectable import CTE, LateralFromClause

from app.crud._check_health import silent_after_seconds
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult

# The most returns of one check on one agent that are read: far more than are counted.
_MOST_RETURNS = 50


class Runner(NamedTuple):
    """A check on one of the agents that run it, asked about at `at` by the server's
    clock, or, with `own_clock`, by the agent's."""

    check_id: UUID
    agent_id: UUID
    at: datetime
    own_clock: bool
    # `at` is now: every result there is was measured by then.
    is_now: bool


class Standing(NamedTuple):
    """How a check stood on one agent at a moment; None where no result says."""

    check_id: UUID
    agent_id: UUID
    # The moment by the agent's clock.
    at: datetime
    # Its last run begun by then.
    passed: bool | None
    ran_at: datetime | None
    latency_ms: float | None
    attempts: int | None
    # The run after that, and its newest.
    next_passed: bool | None
    newest_passed: bool | None


class Return(NamedTuple):
    """A run that passed after a failed one, or after a failed attempt of its own."""

    check_id: UUID
    agent_id: UUID
    ran_at: datetime
    latency_ms: float | None
    attempts: int | None


def _seconds(value: ColumnElement[int]) -> ColumnElement[timedelta]:
    return func.make_interval(0, 0, 0, 0, 0, 0, value)


def _attempts() -> ColumnElement[int | None]:
    """How many attempts the run took, as the agent says last in its metrics: read as
    text, since stored metrics may be no JSON the database takes."""
    return cast(
        func.substring(CheckResult.metrics, r'.*"attempts": ?([0-9]{1,4})'), Integer
    )


def _asked(runners: Collection[Runner]) -> CTE:
    """`runners`, each with its moment by its agent's clock."""
    given = values(
        column("check_id", Uuid),
        column("agent_id", Uuid),
        column("at", DateTime(timezone=True)),
        column("own_clock", Boolean),
        column("is_now", Boolean),
        name="given",
    ).data([tuple(each) for each in runners])
    behind = case(
        (given.c.own_clock, 0),
        else_=func.coalesce(Agent.clock_behind_seconds, 0)
        - func.coalesce(Agent.clock_ahead_seconds, 0),
    )
    return (
        select(
            given.c.check_id,
            given.c.agent_id,
            (given.c.at - _seconds(behind)).label("at"),
            given.c.is_now,
            _seconds(silent_after_seconds()).label("silent"),
        )
        .join(Agent, Agent.id == given.c.agent_id)
        .join(Check, Check.id == given.c.check_id)
        .where(Check.enabled.is_(True))
        .cte("asked")
    )


class ParentOutageCRUD:
    """Reads the results of the checks above another."""

    @staticmethod
    async def standings(
        db: AsyncSession, runners: Collection[Runner]
    ) -> list[Standing]:
        """How each stood, by the results no older than the check's silence threshold
        then. A disabled check, and one with no such result, is left out. One statement,
        three index probes a runner."""
        if not runners:
            return []
        asked = _asked(runners)
        by_then = case(
            (asked.c.is_now, literal("infinity").cast(DateTime(timezone=True))),
            else_=asked.c.at,
        )
        of_runner = and_(
            CheckResult.check_id == asked.c.check_id,
            CheckResult.agent_id == asked.c.agent_id,
        )
        since = CheckResult.timestamp >= asked.c.at - asked.c.silent

        def one(name: str, *where: ColumnElement[bool]) -> LateralFromClause:
            newest_first = CheckResult.timestamp.desc()
            return (
                select(
                    CheckResult.success,
                    CheckResult.timestamp,
                    CheckResult.latency_ms,
                    _attempts().label("attempts"),
                )
                .where(of_runner, *where)
                .order_by(
                    CheckResult.timestamp if name == "following" else newest_first
                )
                .limit(1)
                .correlate(asked)
                .lateral(name)
            )

        last = one("last", since, CheckResult.timestamp <= by_then)
        following = one(
            "following",
            CheckResult.timestamp > by_then,
            CheckResult.timestamp <= asked.c.at + asked.c.silent,
        )
        newest = one("newest", since)
        rows = await db.execute(
            select(
                asked.c.check_id,
                asked.c.agent_id,
                asked.c.at,
                last.c.success,
                last.c.timestamp,
                last.c.latency_ms,
                last.c.attempts,
                following.c.success,
                newest.c.success,
            )
            .select_from(asked)
            .join(newest, true())
            .outerjoin(last, true())
            .outerjoin(following, true())
        )
        return [Standing(*row) for row in rows.all()]

    @staticmethod
    async def returns(
        db: AsyncSession, runners: Collection[Runner], within: timedelta
    ) -> list[Return]:
        """Each one's runs that passed after a failure, of those begun in the time
        `within` before its moment, newest first."""
        if not runners:
            return []
        asked = _asked(runners)
        runs = (
            select(
                CheckResult.check_id,
                CheckResult.agent_id,
                CheckResult.timestamp,
                CheckResult.success,
                CheckResult.latency_ms,
                _attempts().label("attempts"),
                func.lag(CheckResult.success)
                .over(
                    partition_by=(CheckResult.check_id, CheckResult.agent_id),
                    order_by=CheckResult.timestamp,
                )
                .label("before"),
            )
            .join(
                asked,
                and_(
                    CheckResult.check_id == asked.c.check_id,
                    CheckResult.agent_id == asked.c.agent_id,
                    CheckResult.timestamp > asked.c.at - within,
                    or_(asked.c.is_now, CheckResult.timestamp <= asked.c.at),
                ),
            )
            .subquery()
        )
        came_back = (
            select(
                runs,
                func.row_number()
                .over(
                    partition_by=(runs.c.check_id, runs.c.agent_id),
                    order_by=runs.c.timestamp.desc(),
                )
                .label("place"),
            )
            .where(
                runs.c.success,
                or_(runs.c.before.is_(False), runs.c.attempts > 1),
            )
            .subquery()
        )
        rows = await db.execute(
            select(
                came_back.c.check_id,
                came_back.c.agent_id,
                came_back.c.timestamp,
                came_back.c.latency_ms,
                came_back.c.attempts,
            )
            .where(came_back.c.place <= _MOST_RETURNS)
            .order_by(came_back.c.timestamp.desc())
        )
        return [Return(*row) for row in rows.all()]

    @staticmethod
    async def runs_before(
        db: AsyncSession,
        check_id: UUID,
        agent_id: UUID,
        at: datetime,
        within: timedelta,
    ) -> list[tuple[datetime, bool, float | None]]:
        """A check's runs on an agent begun in the time `within` before `at`, newest
        first: when, whether it passed, and its latency."""
        # unbounded-reads: the runs of one check on one agent within a day at most
        rows = await db.execute(
            select(CheckResult.timestamp, CheckResult.success, CheckResult.latency_ms)
            .where(
                CheckResult.check_id == check_id,
                CheckResult.agent_id == agent_id,
                CheckResult.timestamp < at,
                CheckResult.timestamp > at - within,
            )
            .order_by(CheckResult.timestamp.desc())
        )
        return [(at_, passed, latency) for at_, passed, latency in rows.all()]
