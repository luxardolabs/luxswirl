"""How the checks above another, or above an agent, stood at one moment.

A result is dated by its agent's clock, so a moment is asked about as that agent's clock
showed it.
"""

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Boolean,
    DateTime,
    Integer,
    Interval,
    SQLColumnExpression,
    Uuid,
    and_,
    case,
    cast,
    column,
    func,
    literal,
    literal_column,
    null,
    or_,
    select,
    true,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.elements import ColumnClause
from sqlalchemy.sql.selectable import LateralFromClause, TableValuedAlias

from app.core.liveness import silent_after
from app.models.agent_model import Agent
from app.models.check_result_model import CheckResult

# Named here, once: a statement with an alias made for it alone is compiled each time.
_RUN = aliased(CheckResult, name="run")
_EARLIER = aliased(CheckResult, name="earlier")
_MOMENT = aliased(CheckResult, name="moment")
# What may follow the attempts in a run's metrics, and then some: the agent writes them last.
_METRICS_END = 64


class Runner(NamedTuple):
    """A check on one of the agents that run it, asked about at one moment."""

    check_id: UUID
    agent_id: UUID
    # By the agent's clock.
    at: datetime
    # How long before then a result of its may be and still say how it stood.
    silent: timedelta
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


class Failing(NamedTuple):
    """The run of failures of what depends on a check, as one of the agents that run the
    check would date it: the moments it was found failing at."""

    check_id: UUID
    agent_id: UUID
    # Its newest moment and its oldest.
    newest: datetime
    oldest: datetime
    # The check's runs begun since then are asked how many attempts they took.
    retries_since: datetime
    # How far that agent's clock is ahead of the one the moments were dated by.
    ahead: timedelta
    # How long each attempt before a run's last took at most, and the run itself.
    attempt_seconds: int
    run_seconds: int


class Results(NamedTuple):
    """The moments of a run of failures: a check's results on an agent."""

    check_id: UUID
    agent_id: UUID


def _seconds(value: ColumnElement[Any]) -> ColumnElement[timedelta]:
    return func.make_interval(0, 0, 0, 0, 0, 0, value)


def attempts_in(metrics: SQLColumnExpression[str | None]) -> ColumnElement[int | None]:
    """How many attempts the run took, as the agent says last in its metrics: read as
    text, since stored metrics may be no JSON the database takes. Most took one, which
    is seen without the pattern, a tenth of its cost: a check's runs of days are read."""
    return case(
        (metrics.like('%"attempts":1}'), 1),
        else_=cast(
            func.substring(
                func.right(metrics, _METRICS_END), r'.*"attempts": ?([0-9]{1,4})'
            ),
            Integer,
        ),
    )


def _rows(
    rows: Collection[tuple[Any, ...]], *columns: ColumnClause[Any]
) -> TableValuedAlias:
    """`rows` as a table: an array a column, since SQLAlchemy compiles a statement with
    VALUES again each time it is run."""
    arrays = [
        literal(list(each), ARRAY(of.type))
        for each, of in zip(zip(*rows, strict=True), columns, strict=True)
    ]
    return func.unnest(*arrays).table_valued(*columns, name="given").render_derived()


class ParentOutageCRUD:
    """Reads the results of the checks above another."""

    @staticmethod
    async def clocks_ahead(
        db: AsyncSession, agent_ids: Collection[UUID]
    ) -> dict[UUID, timedelta]:
        """How far each agent's clock is ahead of the server's; behind is below zero."""
        if not agent_ids:
            return {}
        rows = await db.execute(
            select(
                Agent.id,
                func.coalesce(Agent.clock_ahead_seconds, 0)
                - func.coalesce(Agent.clock_behind_seconds, 0),
            ).where(Agent.id.in_(agent_ids))
        )
        return {agent_id: timedelta(seconds=ahead) for agent_id, ahead in rows}

    @staticmethod
    async def standings(
        db: AsyncSession, runners: Collection[Runner]
    ) -> list[Standing]:
        """How each stood, by the results no older than its `silent` then. One with no
        such result is left out. One statement, three index probes a runner."""
        if not runners:
            return []
        asked = _rows(
            runners,
            column("check_id", Uuid),
            column("agent_id", Uuid),
            column("at", DateTime(timezone=True)),
            column("silent", Interval),
            column("is_now", Boolean),
        )
        by_then = case(
            (asked.c.is_now, literal("infinity").cast(DateTime(timezone=True))),
            else_=asked.c.at,
        )
        of_runner = and_(
            CheckResult.check_id == asked.c.check_id,
            CheckResult.agent_id == asked.c.agent_id,
            # The chunks to look in, told as the statement is planned.
            CheckResult.timestamp >= min(each.at - each.silent for each in runners),
        )
        since = CheckResult.timestamp >= asked.c.at - asked.c.silent

        def one(name: str, *where: ColumnElement[bool]) -> LateralFromClause:
            newest_first = CheckResult.timestamp.desc()
            return (
                select(
                    CheckResult.success,
                    CheckResult.timestamp,
                    CheckResult.latency_ms,
                    # Asked of a run that passed alone: it is what a retry changes.
                    case(
                        (CheckResult.success, attempts_in(CheckResult.metrics)),
                        else_=null(),
                    ).label("attempts"),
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
    async def returns_counted(
        db: AsyncSession,
        failing: Collection[Failing],
        moments: Results | timedelta,
        most: int,
    ) -> dict[tuple[UUID, UUID], int]:
        """Between how many of the moments of each run of failures its check came back
        on that agent: it passed after a failed run, or after a failed attempt of its
        own. By check and agent, `most` at most; none is left out.

        `moments` are the results the failures are, or how far apart they are when
        nothing was stored of them. One statement. It goes from the newest return back
        to the one before the moment that return followed, so it reads the check's runs
        no further than the last of `most` such returns.
        """
        if not failing:
            return {}
        given = _rows(
            failing,
            column("check_id", Uuid),
            column("agent_id", Uuid),
            column("upto", DateTime(timezone=True)),
            column("oldest", DateTime(timezone=True)),
            column("retries_since", DateTime(timezone=True)),
            column("ahead", Interval),
            column("attempt_seconds", Integer),
            column("run_seconds", Integer),
        )
        hop = select(given, literal(0).label("returns")).cte("hop", recursive=True)

        # The chunks the runs, and the moments, are in, told as it is planned.
        newest = max(each.newest for each in failing)
        begun_since = min(
            each.oldest - timedelta(seconds=each.run_seconds) for each in failing
        )
        read = (
            select(
                _RUN.timestamp.label("ran_at"),
                _RUN.success,
                _RUN.latency_ms,
                case(
                    (
                        _RUN.timestamp > hop.c.retries_since,
                        func.coalesce(attempts_in(_RUN.metrics), 1),
                    ),
                    else_=1,
                ).label("attempts"),
            )
            .where(
                _RUN.check_id == hop.c.check_id,
                _RUN.agent_id == hop.c.agent_id,
                _RUN.timestamp <= hop.c.upto,
                _RUN.timestamp > hop.c.oldest - _seconds(hop.c.run_seconds),
                _RUN.timestamp <= newest,
                _RUN.timestamp > begun_since,
            )
            .order_by(_RUN.timestamp.desc())
            # Apart from what follows, which would carry the metrics of every run along.
            .offset(literal_column("0"))
            .correlate(hop)
            .subquery("read")
        )
        runs = (
            select(
                read,
                func.lead(read.c.success)
                .over(order_by=read.c.ran_at.desc())
                .label("passed_before"),
            )
            .correlate(hop)
            .lateral("runs")
        )
        # The run before the first that is read: older, but no silence.
        passed_before = func.coalesce(
            runs.c.passed_before,
            select(_EARLIER.success)
            .where(
                _EARLIER.check_id == hop.c.check_id,
                _EARLIER.agent_id == hop.c.agent_id,
                _EARLIER.timestamp < runs.c.ran_at,
                _EARLIER.timestamp <= newest,
                _EARLIER.timestamp
                > min(
                    each.oldest
                    - timedelta(seconds=each.run_seconds)
                    - silent_after(each.run_seconds)
                    for each in failing
                ),
            )
            .order_by(_EARLIER.timestamp.desc())
            .limit(1)
            .correlate(hop, runs)
            .scalar_subquery(),
        )
        attempts = runs.c.attempts
        # As `check_retry.last_attempt_began_by` has it.
        back_at = (
            runs.c.ran_at
            + _seconds(
                func.least((attempts - 1) * hop.c.attempt_seconds, hop.c.run_seconds)
            )
            + _seconds(func.coalesce(runs.c.latency_ms, 0) / 1000.0)
        )
        back = (
            select(back_at.label("at"))
            .where(
                runs.c.success,
                or_(passed_before.is_(False), attempts > 1),
                back_at <= hop.c.upto,
                back_at > hop.c.oldest,
            )
            .order_by(runs.c.ran_at.desc())
            .limit(1)
            .correlate(hop)
            .lateral("back")
        )
        if isinstance(moments, timedelta):
            apart = moments.total_seconds()
            passed_by = func.extract("epoch", back.c.at - hop.c.oldest) / apart
            before = select(
                (hop.c.oldest + _seconds((func.ceil(passed_by) - 1) * apart)).label(
                    "at"
                )
            )
        else:
            dated = _MOMENT.timestamp + hop.c.ahead
            before = (
                select(dated.label("at"))
                .where(
                    _MOMENT.check_id == moments.check_id,
                    _MOMENT.agent_id == moments.agent_id,
                    _MOMENT.timestamp < back.c.at - hop.c.ahead,
                    _MOMENT.timestamp >= hop.c.oldest - hop.c.ahead,
                    _MOMENT.timestamp
                    <= max(each.newest - each.ahead for each in failing),
                    _MOMENT.timestamp
                    >= min(each.oldest - each.ahead for each in failing),
                )
                .order_by(_MOMENT.timestamp.desc())
                .limit(1)
            )
        followed = before.correlate(hop, back).lateral("followed")
        hop = hop.union_all(
            select(
                hop.c.check_id,
                hop.c.agent_id,
                followed.c.at,
                hop.c.oldest,
                hop.c.retries_since,
                hop.c.ahead,
                hop.c.attempt_seconds,
                hop.c.run_seconds,
                hop.c.returns + 1,
            )
            .select_from(hop)
            .join(back, true())
            .join(followed, true())
            .where(hop.c.returns < most)
        )
        rows = await db.execute(
            select(hop.c.check_id, hop.c.agent_id, func.max(hop.c.returns)).group_by(
                hop.c.check_id, hop.c.agent_id
            )
        )
        return {(check_id, agent_id): count for check_id, agent_id, count in rows}

    @staticmethod
    async def results_before(
        db: AsyncSession,
        results: Results,
        at: datetime,
        most: int,
        *,
        within: timedelta | None,
    ) -> list[tuple[datetime, bool, float | None]]:
        """A check's newest results on an agent before `at`, `most` at most, newest
        first: when, whether it passed, and its latency. `within` a time before `at`
        only the days in it are looked in."""
        query = select(
            CheckResult.timestamp, CheckResult.success, CheckResult.latency_ms
        ).where(
            CheckResult.check_id == results.check_id,
            CheckResult.agent_id == results.agent_id,
            CheckResult.timestamp < at,
        )
        if within is not None:
            query = query.where(CheckResult.timestamp > at - within)
        rows = await db.execute(
            query.order_by(CheckResult.timestamp.desc()).limit(most)
        )
        return [(at_, passed, latency) for at_, passed, latency in rows.all()]
