"""
Recurring outage core service - the checks whose outages repeat on a schedule.

"Every 12 h at 06:11 and 18:11" points at a cron job or an automatic update where a list
of outages does not. The rule for what is a schedule is `app/core/recurrence.py`'s.
"""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from statistics import median
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.display_settings import current_display_settings
from app.core.long_reading import takes_a_turn
from app.core.maintenance_schedule import read_time_zone
from app.core.outage_span import OutageSpan
from app.core.recurrence import MIN_REPEATS, Schedule, find_schedule
from app.core.telemetry import spanned
from app.models.enum_model import CheckType
from app.schemas.recurring_outage_schema import (
    MAX_RECURRING,
    RecurringOutage,
    RecurringOutages,
    RecurringOutagesQuery,
)
from app.services.core.outage_core_service import WINDOW_SECONDS, OutageCoreService

# The most runs of failures one answer is made from.
MAX_RUNS = 20_000
_UTC = ZoneInfo("UTC")
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
# How often a heartbeat is judged: its own period is its job's, not how often it is
# looked at.
_HEARTBEAT_JUDGED = timedelta(minutes=1)


def _words(schedule: Schedule) -> str:
    """The schedule as a person says it."""
    period, times = schedule.period, schedule.times()
    if not times:
        hours, minutes = divmod(round(period / timedelta(minutes=1)), 60)
        length = f"{hours} h {minutes} min" if minutes else f"{hours} h"
        return f"every {length}, at no fixed time of day"
    if period == _HOUR:
        past = [str(moment // 60) for moment in schedule.moments]
        return f"every hour at {_listed(past)} minutes past"
    if period > _DAY:
        return f"every week on {_listed(times)}"
    every = "day" if period == _DAY else f"{period // _HOUR} h"
    return f"every {every} at {_listed(times)}"


def _listed(words: Sequence[str]) -> str:
    return " and ".join([", ".join(words[:-1]), words[-1]] if words[1:] else words)


def _recurring(
    of_check: Sequence[OutageSpan], now: datetime, zones: Sequence[ZoneInfo]
) -> RecurringOutage | None:
    """The schedule a check's outages keep, if they do."""
    # When one that was going on before the window began is not known, nor is one's near
    # the oldest failure read, where more had failed than were read, or near the oldest
    # result kept, where nothing says what came before it.
    spans = [span for span in of_check if span.dated]
    check = of_check[0].check
    schedule = find_schedule(
        [span.started_at for span in spans],
        now,
        interval=(
            _HEARTBEAT_JUDGED
            if check.check_type == CheckType.HEARTBEAT
            else timedelta(seconds=check.interval_seconds or 60)
        ),
        zones=zones,
    )
    if schedule is None:
        return None
    on_it = [spans[place] for place in schedule.members]
    lengths = [
        (span.ended_at - span.started_at).total_seconds()
        for span in on_it
        if span.ended_at is not None
    ]
    return RecurringOutage(
        check_id=check.id,
        check_name=check.display_name,
        check_type=check.check_type,
        schedule=_words(schedule),
        period_minutes=round(schedule.period / timedelta(minutes=1)),
        times=schedule.times(),
        time_zone=None if schedule.zone is None else str(schedule.zone),
        outages=len(on_it),
        missed=schedule.missed,
        other_outages=len(of_check) - len(on_it),
        typical_duration_seconds=int(median(lengths)) if lengths else None,
        first_started_at=min(span.started_at for span in on_it),
        last_started_at=max(span.started_at for span in on_it),
    )


def _all_recurring(
    spans: Mapping[UUID, Sequence[OutageSpan]], now: datetime, zone: ZoneInfo
) -> list[RecurringOutage]:
    zones = [zone] if zone == _UTC else [zone, _UTC]
    found = [
        recurring
        for of_check in spans.values()
        if of_check[0].check.enabled
        and (recurring := _recurring(of_check, now, zones)) is not None
    ]
    return sorted(found, key=lambda each: (-each.outages, each.check_name))


class RecurringOutageCoreService:
    """Names the checks that fail on a schedule."""

    @staticmethod
    @takes_a_turn
    @spanned()
    async def find(db: AsyncSession, asked: RecurringOutagesQuery) -> RecurringOutages:
        """The enabled checks whose outages of the last days repeat on a schedule. It
        tells when a check fails, never what it said, so every role reads the same."""
        now = utc_now()
        since = now - timedelta(days=asked.days)
        zone = read_time_zone(asked.time_zone or current_display_settings().timezone)
        stop = OutageCoreService.stop_after(WINDOW_SECONDS)
        known = await OutageCoreService.begun_since(
            db, since, now, limit=MAX_RUNS, stop=stop
        )
        # The checks with enough outages for a schedule: of no other is a start counted.
        enough = [
            of_check
            for of_check in known.by_check.values()
            if of_check[0].check.enabled
            and sum(span.dated for span in of_check) >= MIN_REPEATS
        ]
        judged_since = await OutageCoreService.judge_starts(db, enough, stop)
        # Off the event loop: a fleet that flaps has thousands of outages to compare.
        found = await asyncio.to_thread(_all_recurring, known.by_check, now, zone)
        return RecurringOutages(
            since=max(known.known_since, judged_since or known.known_since),
            time_zone=str(zone),
            count=len(found),
            checks=found[:MAX_RECURRING],
        )
