"""Outage history CRUD - when checks failed, for how long, and how fast they answer."""

from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    Interval,
    Row,
    bindparam,
    column,
    func,
    select,
    table,
    text,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.check_result_model import CheckResult

type AggregateRow = Row[*tuple[object, ...]]

# The hourly aggregate, as `app/db/database.py` creates it.
_HOURLY = table(
    "check_results_hourly",
    column("check_id", PG_UUID(as_uuid=True)),
    column("bucket", DateTime(timezone=True)),
    column("check_count", Integer),
    column("avg_latency", Float),
    column("success_rate", Float),
)

# The most failures one answer is made from: whole hours of them count as one.
MAX_PIECES = 100_000
# After every result.
_NEVER = datetime(9999, 1, 1, tzinfo=UTC)

# How long before a window the last result of an agent is looked for: a check that runs
# once a month has one by then. An outage goes on through a silence no longer than that.
LOOKS_BACK = timedelta(days=40)

_CHECK_IDS = bindparam("check_ids", type_=ARRAY(PG_UUID(as_uuid=True)))

# Each agent's runs of failures of each check since :start. The failures alone are read,
# by hours, and an hour with nothing between its first and its last failure that ends an
# outage is taken whole. In the others each failure asks the index whether something came
# between it and the one before. Ordering every result of the window would outlast the
# statement timeout.
#
# What ends an outage is a success: the agent's own for a replicate check, whose agents
# each speak for themselves, and any agent's for another, which runs in one place at a
# time and may have moved. But a check that has one place now may have been replicate
# then, and a success of an agent that ran beside this one ended nothing of its. The two
# ran beside each other where they took turns: of the gaps between this agent's results,
# the one asked about and the two on either side of it, the other ran one to three times
# in that one and in two more at least (three, since one of them may be held up). One
# that a check moved to and came back from ran in one gap alone. The rule goes by the
# results, never by the check's interval, which may have been another then.
#
# For a check with many such hours, a dead one first of all, asking by the hour would be
# slower than reading its results at once: `passed` says in which hours it had a success,
# and two hours next to each other without one are joined with no question.
#
# An outage does not begin where the reading does. So the last result of each agent from
# before it is taken in (`crossing`) when that one failed, and what came between is judged
# as it is within the window. Whoever wants the start of an outage reads further back by
# this statement, and never asks another way.
#
# Each question names the window beside its own bounds: from those alone the database
# cannot tell which days to leave out before it asks, and opens every one there is.
#
# tests/insights/test_outages_against_results.py holds what this reads to every result.
#
# Whether `passed_by.agent_id` took turns with the agent of `l`, between whose results at
# `l.before` and `l.first_at` it passed. Where nothing is kept of that agent before
# `l.first_at`, `l.before` is the moment results are kept from.
_TOOK_TURNS = """
    SELECT COUNT(*) >= 3 AND BOOL_OR(gaps.since = l.before)
    FROM (
        SELECT
            timestamp AS upto,
            LAG(timestamp) OVER (ORDER BY timestamp) AS since
        FROM (
            SELECT l.before AS timestamp
            WHERE l.before >= CAST(:start AS timestamptz) - INTERVAL '14 days'
            UNION ALL
            (
                SELECT p.timestamp FROM check_results p
                WHERE p.check_id = l.check_id
                    AND p.agent_id = l.agent_id
                    AND p.timestamp < l.before
                    AND p.timestamp >= CAST(:start AS timestamptz) - INTERVAL '14 days'
                ORDER BY p.timestamp DESC LIMIT 2
            )
            UNION ALL
            (
                SELECT n.timestamp FROM check_results n
                WHERE n.check_id = l.check_id
                    AND n.agent_id = l.agent_id
                    AND n.timestamp >= l.first_at
                    AND n.timestamp >= :start
                    AND n.timestamp < CAST(:until AS timestamptz) + INTERVAL '7 days'
                ORDER BY n.timestamp LIMIT 3
            )
        ) own
    ) gaps
    CROSS JOIN LATERAL (
        SELECT COUNT(*) AS turns FROM (
            SELECT 1 FROM check_results o
            WHERE o.check_id = l.check_id
                AND o.agent_id = passed_by.agent_id
                AND o.timestamp > gaps.since
                AND o.timestamp < gaps.upto
                AND o.timestamp >= CAST(:start AS timestamptz) - INTERVAL '14 days'
                AND o.timestamp < CAST(:until AS timestamptz) + INTERVAL '7 days'
            LIMIT 4
        ) few
    ) other
    WHERE other.turns BETWEEN 1 AND 3
"""

_RUNS = """
    WITH failed_hours AS MATERIALIZED (
        SELECT
            check_id,
            agent_id,
            time_bucket(INTERVAL '1 hour', timestamp) AS hour,
            COUNT(*) AS results,
            MIN(timestamp) AS first_at,
            MAX(timestamp) AS last_at
        FROM check_results
        WHERE NOT success
            AND timestamp >= :start
            AND timestamp < :until
            AND (CAST(:check_ids AS uuid[]) IS NULL OR check_id = ANY(:check_ids))
        GROUP BY 1, 2, 3
    ),
    often AS MATERIALIZED (
        SELECT check_id FROM failed_hours
        WHERE results > 1
        GROUP BY check_id HAVING COUNT(*) >= 8
    ),
    passed AS MATERIALIZED (
        SELECT
            r.check_id,
            r.agent_id,
            time_bucket(INTERVAL '1 hour', r.timestamp) AS hour
        FROM often
        JOIN check_results r ON r.check_id = often.check_id
        WHERE r.success AND r.timestamp >= :start AND r.timestamp < :until
        GROUP BY 1, 2, 3
    ),
    judged AS (
        SELECT
            f.*,
            c.assignment_mode = 'replicate' AS replicate,
            often.check_id IS NOT NULL AND CASE
                WHEN c.assignment_mode = 'replicate' THEN here.check_id IS NULL
                ELSE anywhere.check_id IS NULL
            END AS none_passed
        FROM failed_hours f
        JOIN checks c ON c.id = f.check_id
        LEFT JOIN often ON often.check_id = f.check_id
        LEFT JOIN passed here
            ON here.check_id = f.check_id
            AND here.agent_id = f.agent_id
            AND here.hour = f.hour
        LEFT JOIN (SELECT DISTINCT check_id, hour FROM passed) anywhere
            ON anywhere.check_id = f.check_id AND anywhere.hour = f.hour
    ),
    hours AS MATERIALIZED (
        SELECT
            j.*,
            j.none_passed OR j.results = 1 OR NOT EXISTS (
                SELECT 1 FROM check_results s
                WHERE s.check_id = j.check_id
                    AND (NOT j.replicate OR s.agent_id = j.agent_id)
                    AND s.timestamp > j.first_at
                    AND s.timestamp < j.last_at
                    AND s.timestamp >= :start
                    AND s.timestamp < :until
                    AND s.success
            )
            -- Or only of agents that took turns with it all through the hour: asked at
            -- once, or a week beside one that is up would be asked about by the minute.
            OR NOT j.replicate AND NOT EXISTS (
                SELECT 1 FROM check_results s
                WHERE s.check_id = j.check_id
                    AND s.agent_id = j.agent_id
                    AND s.timestamp > j.first_at
                    AND s.timestamp < j.last_at
                    AND s.timestamp >= :start
                    AND s.timestamp < :until
                    AND s.success
            ) AND NOT EXISTS (
                SELECT 1 FROM (
                    SELECT
                        BOOL_OR(success) AS up,
                        COUNT(*) AS turns,
                        SUM(CASE WHEN COUNT(*) <= 3 THEN 1 ELSE 0 END) OVER (
                            PARTITION BY agent_id ORDER BY gap
                            RANGE BETWEEN 2 PRECEDING AND 2 FOLLOWING
                        ) AS near
                    FROM (
                        SELECT
                            s.agent_id,
                            s.success,
                            COUNT(*) FILTER (WHERE s.agent_id = j.agent_id)
                                OVER (ORDER BY s.timestamp) AS gap
                        FROM check_results s
                        WHERE s.check_id = j.check_id
                            AND s.timestamp >= j.first_at
                            AND s.timestamp <= j.last_at
                            AND s.timestamp >= :start
                            AND s.timestamp < :until
                    ) placed
                    WHERE agent_id <> j.agent_id
                    GROUP BY agent_id, gap
                ) others
                WHERE up AND (turns > 3 OR near < 3)
            ) AS whole
        FROM judged j
    ),
    pieces AS (
        SELECT check_id, agent_id, hour, first_at, last_at, results, none_passed
        FROM hours
        WHERE whole
        UNION ALL
        -- Hour by hour (OFFSET 0 keeps it so): the database expects many such hours, and
        -- as a join it would read and sort every failure of the window for the few.
        SELECT
            h.check_id, h.agent_id, h.hour, failed.timestamp, failed.timestamp, 1, false
        FROM hours h
        CROSS JOIN LATERAL (
            SELECT r.timestamp FROM check_results r
            WHERE r.check_id = h.check_id
                AND r.agent_id = h.agent_id
                AND r.timestamp >= h.first_at
                AND r.timestamp <= h.last_at
                AND r.timestamp >= :start
                AND r.timestamp < :until
                AND NOT r.success
            OFFSET 0
        ) failed
        WHERE NOT h.whole
    ),
    newest AS MATERIALIZED (
        SELECT * FROM pieces ORDER BY last_at DESC LIMIT :most
    ),
    -- The failure after the window that an agent's last run may go on to. Runs of two
    -- windows are joined by the reader where no success came between them, and one of an
    -- agent that ran beside it would keep them apart.
    beyond AS (
        SELECT last.check_id, last.agent_id, following.timestamp AS failed_at
        FROM (
            SELECT check_id, agent_id, MAX(last_at) AS last_at
            FROM newest
            GROUP BY check_id, agent_id
        ) last
        JOIN checks c ON c.id = last.check_id
        CROSS JOIN LATERAL (
            SELECT r.timestamp, r.success FROM check_results r
            WHERE r.check_id = last.check_id
                AND r.agent_id = last.agent_id
                AND r.timestamp > last.last_at
                AND r.timestamp >= :start
                AND r.timestamp < CAST(:until AS timestamptz) + INTERVAL '7 days'
            ORDER BY r.timestamp LIMIT 1
        ) following
        WHERE c.assignment_mode <> 'replicate'
            AND NOT following.success
            AND following.timestamp >= :until
    ),
    -- The failure before the window that an agent's first run may go on from: its last
    -- result then. It may have none in the window: a replicate check's agent that has
    -- passed since, or the one a check moved from.
    asked AS (
        SELECT DISTINCT check_id FROM newest
    ),
    last_ran AS (
        SELECT DISTINCT
            check_id, agent_id, CAST(:oldest AS timestamptz) AS since
        FROM newest
        UNION ALL
        -- A week, since most agents never ran it, and every day is asked for those.
        SELECT c.id, a.id, CAST(:start AS timestamptz) - INTERVAL '7 days'
        FROM checks c
        CROSS JOIN agents a
        WHERE c.assignment_mode = 'replicate'
            AND CAST(:others AS uuid[]) IS NOT NULL
            AND (
                c.id = ANY(CAST(:others AS uuid[]))
                OR c.id IN (SELECT check_id FROM asked)
            )
            AND (c.id, a.id) NOT IN (SELECT check_id, agent_id FROM newest)
        UNION ALL
        SELECT
            asked.check_id, last.agent_id, CAST(:oldest AS timestamptz)
        FROM asked
        JOIN checks c ON c.id = asked.check_id AND c.assignment_mode <> 'replicate'
        CROSS JOIN LATERAL (
            SELECT p.agent_id FROM check_results p
            WHERE p.check_id = asked.check_id
                AND p.timestamp < :start
                AND p.timestamp >= :oldest
            ORDER BY p.timestamp DESC LIMIT 1
        ) last
    ),
    crossing AS MATERIALIZED (
        SELECT DISTINCT r.check_id, r.agent_id, last.timestamp AS failed_at
        FROM last_ran r
        CROSS JOIN LATERAL (
            SELECT p.timestamp, p.success FROM check_results p
            WHERE p.check_id = r.check_id
                AND p.agent_id = r.agent_id
                AND p.timestamp < :start
                AND p.timestamp >= r.since
                AND p.timestamp >= :oldest
            ORDER BY p.timestamp DESC LIMIT 1
        ) last
        WHERE NOT last.success
    ),
    linked AS (
        SELECT
            *,
            LAG(last_at) OVER by_agent AS before,
            -- An hour between the two may hold successes alone: nothing here says so.
            none_passed AND LAG(none_passed) OVER by_agent
                AND hour - LAG(hour) OVER by_agent <= INTERVAL '1 hour' AS down_between
        FROM (
            SELECT
                check_id, agent_id, hour, first_at, last_at, results, none_passed,
                0 AS side
            FROM newest
            UNION ALL
            SELECT check_id, agent_id, NULL, failed_at, failed_at, 0, false, 1
            FROM beyond
            UNION ALL
            SELECT check_id, agent_id, NULL, failed_at, failed_at, 0, false, -1
            FROM crossing
        ) every_piece
        WINDOW by_agent AS (PARTITION BY check_id, agent_id ORDER BY first_at)
    ),
    numbered AS (
        SELECT
            l.check_id, l.agent_id, l.first_at, l.last_at, l.results, l.side,
            COUNT(*) FILTER (
                WHERE l.before IS NULL
                    OR l.down_between IS NOT TRUE AND EXISTS (
                        -- The agent's own, found by index however long it was silent.
                        SELECT 1 FROM check_results s
                        WHERE s.check_id = l.check_id
                            AND s.agent_id = l.agent_id
                            AND s.timestamp > l.before
                            AND s.timestamp < l.first_at
                            AND s.timestamp >= :start
                            AND s.timestamp < CAST(:until AS timestamptz)
                                + INTERVAL '7 days'
                            AND s.success
                    )
                    OR l.down_between IS NOT TRUE
                    AND c.assignment_mode <> 'replicate'
                    AND EXISTS (
                        SELECT 1 FROM (
                            SELECT s.agent_id FROM check_results s
                            WHERE s.check_id = l.check_id
                                AND s.timestamp > l.before
                                AND s.timestamp < l.first_at
                                AND s.timestamp >= :start
                                AND s.timestamp < CAST(:until AS timestamptz)
                                    + INTERVAL '7 days'
                                AND s.success
                                AND s.agent_id <> l.agent_id
                            UNION ALL
                            -- What came before the window, by itself: few ask that.
                            SELECT s.agent_id FROM check_results s
                            WHERE l.before < :start
                                AND s.check_id = l.check_id
                                AND s.timestamp > l.before
                                AND s.timestamp < :start
                                AND s.timestamp >= :oldest
                                AND s.success
                                AND s.agent_id <> l.agent_id
                        ) passed_by
                        WHERE NOT ({TOOK_TURNS})
                    )
            ) OVER (
                PARTITION BY l.check_id, l.agent_id ORDER BY l.first_at
            ) AS run
        FROM linked l
        JOIN checks c ON c.id = l.check_id
    ),
    runs AS (
        SELECT
            check_id,
            agent_id,
            MIN(first_at) FILTER (WHERE side = 0) AS started_at,
            MAX(last_at) FILTER (WHERE side <= 0) AS last_failed_at,
            CAST(SUM(results) AS bigint) AS failures,
            MAX(first_at) FILTER (WHERE side = 1) AS goes_on_at,
            MAX(first_at) FILTER (WHERE side = -1) AS failed_before
        FROM numbered
        GROUP BY check_id, agent_id, run
        HAVING NOT BOOL_AND(side = 1)
    )
""".replace("{TOOK_TURNS}", _TOOK_TURNS)

# Whether each check passed between two times, by the success that would have ended an
# outage going on then: its agent's own, or, for a check that has one place, one of an
# agent that took no turns with it (`_RUNS`), since the last result kept of its own.
_PASSED = """
    SELECT
        CASE
            -- The newest first, never EXISTS: what is asked about began after a
            -- success, and months of failures may lie before that one.
            WHEN (
                SELECT r.timestamp FROM check_results r
                WHERE r.agent_id = l.agent_id
                    AND r.check_id = l.check_id AND r.success
                    AND r.timestamp > l.since AND r.timestamp < l.first_at
                    AND r.timestamp >= :start AND r.timestamp < :until
                ORDER BY r.timestamp DESC LIMIT 1
            ) IS NOT NULL THEN true
            WHEN l.alone THEN false
            ELSE (
                SELECT 1 FROM (
                    SELECT s.agent_id FROM check_results s
                    WHERE s.check_id = l.check_id
                        AND s.agent_id <> l.agent_id AND s.success
                        AND s.timestamp > l.before AND s.timestamp < l.first_at
                        AND s.timestamp >= :start AND s.timestamp < :until
                    ORDER BY s.timestamp DESC OFFSET 0
                ) passed_by
                WHERE NOT ({TOOK_TURNS})
                LIMIT 1
            ) IS NOT NULL
        END AS passed
    FROM (
        SELECT
            failed.*,
            COALESCE(
                (
                    SELECT r.timestamp FROM check_results r
                    WHERE NOT failed.alone
                        AND r.agent_id = failed.agent_id
                        AND r.check_id = failed.check_id
                        AND r.timestamp > failed.since
                        AND r.timestamp < failed.first_at
                        AND r.timestamp >= :start AND r.timestamp < :until
                    ORDER BY r.timestamp DESC LIMIT 1
                ),
                failed.since
            ) AS before
        FROM (
            SELECT
                w.check_id, w.since, w.until AS first_at, w.place,
                w.agent_id IS NOT NULL AS alone,
                COALESCE(w.agent_id, (
                    SELECT r.agent_id FROM check_results r
                    WHERE r.check_id = w.check_id AND r.timestamp = w.until
                        AND r.timestamp >= :start AND r.timestamp <= :until
                )) AS agent_id
            FROM unnest(:check_ids, :agent_ids, :since, :upto)
                WITH ORDINALITY AS w(check_id, agent_id, since, until, place)
            OFFSET 0
        ) failed
        OFFSET 0
    ) l
    ORDER BY l.place
""".replace("{TOOK_TURNS}", _TOOK_TURNS)


class OutageHistoryCRUD:
    """Reads checks' runs of failures and their usual response times."""

    @staticmethod
    async def failure_runs(
        db: AsyncSession,
        since: datetime,
        *,
        limit: int,
        check_ids: Collection[UUID] | None = None,
        start: datetime | None = None,
        until: datetime | None = None,
        others: Collection[UUID] | None = None,
    ) -> tuple[list[AggregateRow], bool]:
        """The `limit` runs of failures since `since` (of `check_ids`, when given) that
        failed last, the one that began last first, and whether those are all there
        were: check_id, agent_id, started_at, last_failed_at,
        failures, ended_at (None when nothing ended it yet), goes_on_at (its next failure,
        past `until`, when it goes on there), failed_before (the last failure before the
        window that it goes on from, looked for as long as `LOOKS_BACK`) and
        behind_seconds (its agent's clock's).

        Beside them, with no `started_at`, are the runs of those checks that were going on
        as the window began and have no failure in it. For the part that a window begins
        with, `others` are the checks with a run in a later part: of the replicate ones
        among them and here, every agent is asked, since one that only passed in the
        window may have held an outage together.

        The next success ends a run: the agent's own for a replicate check, whose
        agents each speak for themselves, and any agent's for another, which runs in
        one place at a time and may have moved. A success of one that ran beside the
        agent, when the check was replicate, ends nothing of its (`_RUNS`).

        A long window is read in parts, each its own call, from `start` up to `until`:
        a run cut where two parts meet is joined again by the reader."""
        start = start or since
        result = await db.execute(
            text(
                _RUNS
                + """
                , told AS (
                    (
                        SELECT * FROM runs
                        WHERE started_at IS NOT NULL
                        ORDER BY last_failed_at DESC, check_id LIMIT :limit
                    )
                    UNION ALL
                    SELECT * FROM runs WHERE started_at IS NULL
                )
                SELECT
                    r.check_id, r.agent_id, r.started_at, r.last_failed_at,
                    r.failures, r.failed_before,
                    a.clock_behind_seconds AS behind_seconds,
                    (SELECT COUNT(*) FROM newest) AS pieces,
                    -- A replicate check's agent says what became of its run with its next
                    -- result, no question of the later ones; any other check with the
                    -- next success at any agent.
                    CASE
                        WHEN c.assignment_mode = 'replicate'
                            THEN CASE WHEN own.success THEN own.timestamp END
                        WHEN r.goes_on_at IS NULL THEN (
                            SELECT n.timestamp FROM check_results n
                            WHERE n.check_id = r.check_id
                                AND n.timestamp > r.last_failed_at
                                AND n.timestamp >= :oldest
                                AND n.success
                            ORDER BY n.timestamp LIMIT 1
                        )
                    END AS ended_at,
                    CASE
                        WHEN c.assignment_mode <> 'replicate' THEN r.goes_on_at
                        WHEN NOT own.success THEN own.timestamp
                    END AS goes_on_at
                FROM told r
                JOIN checks c ON c.id = r.check_id
                JOIN agents a ON a.id = r.agent_id
                LEFT JOIN LATERAL (
                    SELECT n.timestamp, n.success FROM check_results n
                    WHERE c.assignment_mode = 'replicate'
                        AND n.check_id = r.check_id
                        AND n.agent_id = r.agent_id
                        AND n.timestamp > r.last_failed_at
                        AND n.timestamp >= :oldest
                    ORDER BY n.timestamp LIMIT 1
                ) own ON true
                ORDER BY r.last_failed_at DESC, r.check_id
                """
            ).bindparams(_CHECK_IDS),
            {
                "start": start,
                "oldest": start - LOOKS_BACK,
                "others": None if others is None else list(others),
                "until": until or _NEVER,
                "limit": limit,
                "most": MAX_PIECES,
                "check_ids": None if check_ids is None else list(check_ids),
            },
        )
        rows = list(result.all())
        found = sum(row.started_at is not None for row in rows)
        whole = found < limit and (not rows or rows[0].pieces < MAX_PIECES)
        return rows, whole

    @staticmethod
    async def passed_between(
        db: AsyncSession,
        asked: Sequence[tuple[UUID, UUID | None, datetime, datetime]],
    ) -> list[bool]:
        """Of each failure of `asked` (check, agent, since, when it failed), whether a
        success that ends such an outage came between the two times (`_PASSED`): the
        agent's own for a replicate check, or, with None, what ends one of a check that
        has one place. In the order asked."""
        if not asked:
            return []
        result = await db.execute(
            text(_PASSED).bindparams(
                _CHECK_IDS,
                bindparam("agent_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
                bindparam("since", type_=ARRAY(DateTime(timezone=True))),
                bindparam("upto", type_=ARRAY(DateTime(timezone=True))),
                bindparam("start", type_=DateTime(timezone=True)),
                bindparam("until", type_=DateTime(timezone=True)),
            ),
            {
                "check_ids": [check_id for check_id, _, _, _ in asked],
                "agent_ids": [agent_id for _, agent_id, _, _ in asked],
                "since": [since for _, _, since, _ in asked],
                "upto": [until for _, _, _, until in asked],
                "start": min(since for _, _, since, _ in asked),
                "until": max(until for _, _, _, until in asked),
            },
        )
        return list(result.scalars())

    @staticmethod
    async def failed_between(
        db: AsyncSession, asked: Sequence[tuple[UUID, datetime, datetime]]
    ) -> list[bool]:
        """Whether each check of `asked` failed, at any agent, from the first time given
        with it to before the second. In the order asked."""
        if not asked:
            return []
        result = await db.execute(
            text(
                """
                SELECT (
                    SELECT r.timestamp FROM check_results r
                    WHERE r.check_id = w.check_id AND NOT r.success
                        AND r.timestamp >= w.since AND r.timestamp < w.until
                        AND r.timestamp >= :start AND r.timestamp < :until
                    ORDER BY r.timestamp DESC LIMIT 1
                ) IS NOT NULL
                FROM unnest(:check_ids, :since, :upto)
                    WITH ORDINALITY AS w(check_id, since, until, place)
                ORDER BY w.place
                """
            ).bindparams(
                _CHECK_IDS,
                bindparam("since", type_=ARRAY(DateTime(timezone=True))),
                bindparam("upto", type_=ARRAY(DateTime(timezone=True))),
                bindparam("start", type_=DateTime(timezone=True)),
                bindparam("until", type_=DateTime(timezone=True)),
            ),
            {
                "check_ids": [check_id for check_id, _, _ in asked],
                "since": [since for _, since, _ in asked],
                "upto": [until for _, _, until in asked],
                "start": min(since for _, since, _ in asked),
                "until": max(until for _, _, until in asked),
            },
        )
        return list(result.scalars())

    @staticmethod
    async def before_failures(
        db: AsyncSession,
        begun: Sequence[tuple[UUID, UUID | None, datetime, datetime]],
        *,
        most: int,
    ) -> list[AggregateRow]:
        """The `most` results of each check of `begun` (at the agent named, or at any for
        None) before the second time given, and none before the first: up_at (the last
        success among them), oldest_at, how many (results), and first_seen, when the
        agent named first registered. In the order asked."""
        result = await db.execute(
            text(
                """
                SELECT past.up_at, past.oldest_at, past.results, a.first_seen
                FROM unnest(:check_ids, :agent_ids, :since, :before)
                    WITH ORDINALITY AS w(check_id, agent_id, since, before, place)
                LEFT JOIN agents a ON a.id = w.agent_id
                CROSS JOIN LATERAL (
                    SELECT
                        MAX(s.timestamp) FILTER (WHERE s.success) AS up_at,
                        MIN(s.timestamp) AS oldest_at,
                        COUNT(*) AS results
                    FROM (
                        SELECT r.timestamp, r.success FROM check_results r
                        WHERE r.check_id = w.check_id
                            AND (w.agent_id IS NULL OR r.agent_id = w.agent_id)
                            AND r.timestamp >= w.since AND r.timestamp < w.before
                        ORDER BY r.timestamp DESC LIMIT :most
                    ) s
                ) past
                ORDER BY w.place
                """
            ).bindparams(
                _CHECK_IDS,
                bindparam("agent_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
                bindparam("since", type_=ARRAY(DateTime(timezone=True))),
                bindparam("before", type_=ARRAY(DateTime(timezone=True))),
            ),
            {
                "check_ids": [check_id for check_id, _, _, _ in begun],
                "agent_ids": [agent_id for _, agent_id, _, _ in begun],
                "since": [since for _, _, since, _ in begun],
                "before": [before for _, _, _, before in begun],
                "most": most,
            },
        )
        return list(result.all())

    @staticmethod
    async def left_failing(
        db: AsyncSession, run_by: Sequence[tuple[UUID, UUID, datetime]]
    ) -> list[tuple[UUID, UUID, datetime]]:
        """The (check, agent, when) of each agent of `run_by` whose latest result of
        the check failed, no older than the time given with it (its clock's lag
        before that, for a slow one)."""
        if not run_by:
            return []
        result = await db.execute(
            text(
                """
                SELECT w.check_id, w.agent_id, latest.timestamp
                FROM unnest(:check_ids, :agent_ids, :since)
                    AS w(check_id, agent_id, since)
                JOIN agents a ON a.id = w.agent_id
                JOIN LATERAL (
                    SELECT r.timestamp, r.success FROM check_results r
                    WHERE r.check_id = w.check_id AND r.agent_id = w.agent_id
                        AND r.timestamp >= w.since
                            - make_interval(secs => COALESCE(a.clock_behind_seconds, 0))
                    ORDER BY r.timestamp DESC LIMIT 1
                ) latest ON NOT latest.success
                """
            ).bindparams(
                _CHECK_IDS,
                bindparam("agent_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
                bindparam("since", type_=ARRAY(DateTime(timezone=True))),
            ),
            {
                "check_ids": [check_id for check_id, _, _ in run_by],
                "agent_ids": [agent_id for _, agent_id, _ in run_by],
                "since": [since for _, _, since in run_by],
            },
        )
        return [(row.check_id, row.agent_id, row.timestamp) for row in result]

    @staticmethod
    async def results_at(
        db: AsyncSession, moments: Sequence[tuple[UUID, datetime]]
    ) -> dict[tuple[UUID, datetime], AggregateRow]:
        """The result each (check, timestamp) names: its id, http_status_code, metrics
        and error, error_kind and error_type. A check has one result at a time."""
        if not moments:
            return {}
        stamps = [stamp for _, stamp in moments]
        result = await db.execute(
            select(
                CheckResult.check_id,
                CheckResult.timestamp,
                CheckResult.id,
                CheckResult.error,
                CheckResult.error_kind,
                CheckResult.error_type,
                CheckResult.http_status_code,
                CheckResult.metrics,
            ).where(
                # The bounds let TimescaleDB skip every other chunk.
                CheckResult.timestamp >= min(stamps),
                CheckResult.timestamp <= max(stamps),
                tuple_(CheckResult.check_id, CheckResult.timestamp).in_(list(moments)),
            )
        )
        return {(row.check_id, row.timestamp): row for row in result.all()}

    @staticmethod
    async def last_successes(
        db: AsyncSession,
        check_ids: Collection[UUID],
        since: datetime,
        *,
        until: datetime | None = None,
    ) -> dict[UUID, tuple[datetime, UUID]]:
        """When each of `check_ids` last succeeded, and at which agent, for those that
        did since `since` (and before `until`)."""
        if not check_ids:
            return {}
        result = await db.execute(
            text(
                """
                SELECT wanted.check_id, newest.timestamp, newest.agent_id
                FROM unnest(:check_ids) AS wanted(check_id)
                JOIN LATERAL (
                    SELECT r.timestamp, r.agent_id FROM check_results r
                    WHERE r.check_id = wanted.check_id AND r.success
                        AND r.timestamp >= :since AND r.timestamp < :until
                    ORDER BY r.timestamp DESC LIMIT 1
                ) newest ON true
                """
            ).bindparams(_CHECK_IDS),
            {"check_ids": list(check_ids), "since": since, "until": until or _NEVER},
        )
        return {row.check_id: (row.timestamp, row.agent_id) for row in result}

    @staticmethod
    async def failing_since(
        db: AsyncSession,
        asked: Sequence[tuple[UUID, UUID | None, datetime]],
        until: datetime,
    ) -> dict[UUID, datetime]:
        """The first result of each (check, agent, when) after that time, of a check that
        has one place and has not passed from then to `until`: where its outage begins.

        `agent` is the one that passed then, None where nothing did. It is left out when
        that may not be so. A success ends nothing of an agent that ran beside it
        (`_RUNS`): one that failed on both sides of it has a result among the next three,
        else this agent ran more than three times between them. And an outage does not go
        on through a silence longer than `LOOKS_BACK`: one leaves a part half as long,
        counted from that first result, with none."""
        result = await db.execute(
            text(
                """
                SELECT w.check_id, following.failed_at
                FROM unnest(:check_ids, :agent_ids, :since)
                    AS w(check_id, agent_id, since)
                CROSS JOIN LATERAL (
                    SELECT
                        MIN(n.timestamp) AS failed_at,
                        BOOL_OR(n.agent_id <> w.agent_id) AS others
                    FROM (
                        SELECT r.timestamp, r.agent_id FROM check_results r
                        WHERE r.check_id = w.check_id
                            AND r.timestamp > w.since AND r.timestamp > :oldest
                        ORDER BY r.timestamp LIMIT 3
                    ) n
                ) following
                WHERE following.failed_at < :until
                    AND following.others IS NOT TRUE
                    AND NOT EXISTS (
                        SELECT 1
                        FROM generate_series(
                            following.failed_at,
                            CAST(:until AS timestamptz) - :silent,
                            :silent
                        ) AS slice(began)
                        -- One result says enough: as NOT EXISTS, all are read.
                        WHERE (
                            SELECT r.timestamp FROM check_results r
                            WHERE r.check_id = w.check_id
                                AND r.timestamp >= slice.began
                                AND r.timestamp < slice.began + :silent
                                AND r.timestamp >= :oldest AND r.timestamp < :until
                            ORDER BY r.timestamp LIMIT 1
                        ) IS NULL
                    )
                """
            ).bindparams(
                _CHECK_IDS,
                bindparam("agent_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
                bindparam("since", type_=ARRAY(DateTime(timezone=True))),
                bindparam("until", type_=DateTime(timezone=True)),
                bindparam("oldest", type_=DateTime(timezone=True)),
                bindparam("silent", type_=Interval),
            ),
            {
                "check_ids": [check_id for check_id, _, _ in asked],
                "agent_ids": [agent_id for _, agent_id, _ in asked],
                "since": [since for _, _, since in asked],
                "until": until,
                "oldest": min((since for _, _, since in asked), default=until),
                "silent": LOOKS_BACK / 2,
            },
        )
        return {row.check_id: row.failed_at for row in result}

    @staticmethod
    async def response_times(
        db: AsyncSession, *, recent_since: datetime, usual_since: datetime
    ) -> list[AggregateRow]:
        """Each check's mean response time since `recent_since` (`recent_ms`, over
        `recent_count` successful results) beside its usual one (`usual_ms`): the mean
        of its whole hours from `usual_since` to `recent_since` in which nothing
        failed, `usual_hours` of them. A failure's time is not an answer's."""
        recent = (
            select(
                CheckResult.check_id,
                func.avg(CheckResult.latency_ms).label("ms"),
                func.count(CheckResult.latency_ms).label("n"),
            )
            .where(CheckResult.timestamp >= recent_since, CheckResult.success.is_(True))
            .group_by(CheckResult.check_id)
            .subquery("recent")
        )
        results = func.sum(_HOURLY.c.check_count)
        usual = (
            select(
                _HOURLY.c.check_id,
                (
                    func.sum(_HOURLY.c.avg_latency * _HOURLY.c.check_count) / results
                ).label("ms"),
                func.count().label("hours"),
            )
            .where(
                _HOURLY.c.bucket >= usual_since,
                _HOURLY.c.bucket < recent_since - timedelta(hours=1),
                _HOURLY.c.success_rate == 100,
                _HOURLY.c.avg_latency.is_not(None),
            )
            .group_by(_HOURLY.c.check_id)
            .subquery("usual")
        )
        result = await db.execute(
            select(
                recent.c.check_id,
                recent.c.ms.label("recent_ms"),
                recent.c.n.label("recent_count"),
                usual.c.ms.label("usual_ms"),
                usual.c.hours.label("usual_hours"),
            ).join(usual, usual.c.check_id == recent.c.check_id)
        )
        return list(result.all())
