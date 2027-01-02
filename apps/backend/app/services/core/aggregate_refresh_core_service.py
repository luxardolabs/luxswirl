"""
What a refresh of the hourly and daily aggregates may cover.

`check_results_hourly` and `check_results_daily` are kept longer than the results
they are made from. A TimescaleDB refresh computes a bucket again from the results
there are now, so refreshing a span whose results retention has dropped deletes its
history. Every refresh therefore starts where the results are whole:

* no earlier than the retention in force keeps them;
* no earlier than any retention in force before it kept them: raised from 7 days to
  90, retention keeps 90 days only 83 days later. Where the results were whole from
  is recorded as each change is made (`RESULTS_DROPPED_BEFORE`), and at the first
  start that finds none recorded;
* no earlier than the oldest results there are.

A result that arrives late into a span from there on is counted at the next refresh.
"""

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.default_settings import RESULTS_DROPPED_BEFORE
from app.core.telemetry import spanned
from app.crud.setting_crud import SettingCRUD
from app.crud.timescale_crud import TimescaleCRUD
from app.models.enum_model import SettingCategory
from app.models.setting_model import Setting
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.aggregate_refresh")

RESULTS = "check_results"
HOURLY = "check_results_hourly"
DAILY = "check_results_daily"

# How long a refresh may take: it covers nothing retention could drop sooner than
# this after it starts, and a changed retention first runs this much later, once
# every refresh judged by the old one has ended.
REFRESH_MARGIN = timedelta(hours=6)

_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
# How far back each policy looks when the results reach that far. The maintenance
# cycle refreshes everything older.
_HOURLY_REACH = timedelta(days=7)
_DAILY_REACH = timedelta(days=30)
# The least a policy can cover: two buckets, and for the hourly one its end offset.
_HOURLY_LEAST = timedelta(hours=3)
_DAILY_LEAST = timedelta(days=2)
# An hour is refreshed by its policy within two hours of its end.
_SETTLED = timedelta(hours=2)


def hourly_window(kept: timedelta) -> tuple[timedelta, timedelta]:
    """The hourly policy's (start, end) offsets while results are kept `kept`."""
    return max(min(_HOURLY_REACH, kept - REFRESH_MARGIN), _HOURLY_LEAST), _HOUR


def daily_window(kept: timedelta) -> tuple[timedelta, timedelta]:
    """The daily policy's (start, end) offsets while results are kept `kept`.

    Only whole days inside the window are refreshed, and a day's results are
    dropped together, `kept` after it ends: a window starting less than a day
    before that covers no dropped day.
    """
    start = max(min(_DAILY_REACH, kept + _DAY - REFRESH_MARGIN), _DAILY_LEAST)
    return start, _DAY if start >= 3 * _DAY else timedelta(0)


async def _recorded(db: AsyncSession) -> tuple[Setting | None, datetime | None]:
    """The recorded moment before which results may be gone, and its row."""
    row = await SettingCRUD.get_by_key(db, RESULTS_DROPPED_BEFORE)
    if row is None:
        return None, None
    return row, datetime.fromisoformat(row.typed_value)


async def _whole_from(
    db: AsyncSession, margin: timedelta = timedelta(0)
) -> datetime | None:
    """Since when retention as it is now keeps every result, and still will
    `margin` from now; None while no retention is in force."""
    retention = await TimescaleCRUD.get_retention_in_force(db, RESULTS)
    if retention is None:
        return None
    cutoff = retention.cutoff + margin
    # A chunk is dropped whole, once all of it is past the cutoff.
    return await TimescaleCRUD.get_results_chunk_start(db, cutoff) or cutoff


class AggregateRefreshCoreService:
    """The span each refresh of the hourly and daily aggregates covers."""

    @staticmethod
    @spanned()
    async def record_results_kept(db: AsyncSession) -> None:
        """Record since when the results are whole, under the retention in force:
        at every fit, and before the retention changes. The recorded moment only
        ever moves forward."""
        row, recorded = await _recorded(db)
        whole_from = await _whole_from(db)
        if row is None:
            # Whatever was in force before is unknown: only what is there is whole.
            oldest = await TimescaleCRUD.get_oldest_results_chunk_start(db)
            known = [moment for moment in (whole_from, oldest) if moment is not None]
            if not known:
                return
            stored = {"value": max(known).isoformat(), "type": "string"}
            await SettingCRUD.add_setting(
                db,
                Setting(
                    key=RESULTS_DROPPED_BEFORE,
                    category=SettingCategory.DATABASE,
                    value=stored,
                    default_value=stored,
                    display_name="Results may be gone before",
                ),
            )
        elif whole_from is not None and (recorded is None or whole_from > recorded):
            row.set_typed_value(whole_from.isoformat())
            await SettingCRUD.save_setting(db, row)

    @staticmethod
    @spanned()
    async def results_whole_from(db: AsyncSession) -> datetime:
        """Since when every result kept is there: a refresh from here on deletes no
        bucket whose results retention dropped, now or while it runs."""
        _, recorded = await _recorded(db)
        bounds = (
            recorded,
            await _whole_from(db, REFRESH_MARGIN),
            await TimescaleCRUD.get_oldest_results_chunk_start(db),
        )
        return max((b for b in bounds if b is not None), default=utc_now())

    @staticmethod
    @spanned()
    async def results_known_from(db: AsyncSession) -> datetime:
        """Since when no result was dropped, for what is told of them: before then some
        are gone, or there were none yet."""
        _, recorded = await _recorded(db)
        bounds = (
            recorded,
            await _whole_from(db),
            await TimescaleCRUD.get_oldest_results_chunk_start(db),
        )
        return max((b for b in bounds if b is not None), default=utc_now())

    @staticmethod
    @spanned()
    async def refresh_from(db: AsyncSession, aggregate: str) -> datetime:
        """Where a refresh of `aggregate` starts: where the results are whole, and no
        earlier than the aggregate itself is kept."""
        whole_from = await AggregateRefreshCoreService.results_whole_from(db)
        own = await TimescaleCRUD.get_retention_in_force(db, aggregate)
        return whole_from if own is None else max(whole_from, own.cutoff)

    @staticmethod
    @spanned()
    async def fit_refresh_policies(db: AsyncSession) -> None:
        """Set how far back the hourly and daily refresh policies look, by the
        retention of the results in force and what earlier ones dropped."""
        retention = await TimescaleCRUD.get_retention_in_force(db, RESULTS)
        _, recorded = await _recorded(db)
        spans = []
        if retention is not None:
            spans.append(retention.now - retention.cutoff)
        if recorded is not None:
            spans.append(utc_now() - recorded)
        # Whole hours, so a policy is changed at most once an hour.
        kept = min(spans, default=_DAILY_REACH) // _HOUR * _HOUR
        for aggregate, window in (
            (HOURLY, hourly_window(kept)),
            (DAILY, daily_window(kept)),
        ):
            policy = await TimescaleCRUD.get_refresh_policy(db, aggregate)
            if policy is None or (policy.start_offset, policy.end_offset) == window:
                continue
            await TimescaleCRUD.set_refresh_window(db, policy.number, *window)
            logger.info(
                "Changed how far back an aggregate's refresh looks",
                extra={
                    "aggregate": aggregate,
                    "start_offset_hours": window[0] // _HOUR,
                    "end_offset_hours": window[1] // _HOUR,
                },
            )

    @staticmethod
    @spanned()
    async def fit(db: AsyncSession) -> None:
        """Record since when the results are whole, and fit the refresh policies to
        it. Safe from several server processes at once; does nothing on a database
        without TimescaleDB."""
        if not await TimescaleCRUD.has_timescaledb(db):
            return
        await TimescaleCRUD.hold_policies(db)
        await AggregateRefreshCoreService.record_results_kept(db)
        await AggregateRefreshCoreService.fit_refresh_policies(db)

    @staticmethod
    @spanned()
    async def hourly_gaps(db: AsyncSession) -> list[tuple[datetime, datetime]]:
        """The spans of settled hours that hold results but no hourly row, each
        [start, end): what a shorter retention of the aggregate dropped while the
        results stayed."""
        since = await AggregateRefreshCoreService.refresh_from(db, HOURLY)
        since = _hour_of(since + _HOUR - timedelta(microseconds=1))
        until = _hour_of(utc_now() - _SETTLED)
        if since >= until:
            return []
        runs: list[tuple[datetime, datetime]] = []
        for hour in await TimescaleCRUD.get_hours_without_bucket(db, since, until):
            if runs and runs[-1][1] == hour:
                runs[-1] = (runs[-1][0], hour + _HOUR)
            else:
                runs.append((hour, hour + _HOUR))
        gaps = []
        for start, end in runs:
            span = await TimescaleCRUD.get_results_span(db, start, end)
            if span is not None:
                gaps.append((_hour_of(span[0]), _hour_of(span[1]) + _HOUR))
        return gaps


def _hour_of(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)
