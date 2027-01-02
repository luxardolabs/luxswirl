"""
Failed result core service - failed results found across every check, by check.

Each role finds what it may read, and nothing by what it may not. An editor reads an
error whole, so the database searches the text. A viewer reads it as `masked_error`
shows it (the kind in words, a target cut to its host, a script's failure as its type),
so it is that text which is searched: were the stored one, a viewer could learn a hidden
path or token letter by letter, by which searches find something.
"""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_failure import ERROR_TYPE_SHOWN, shown_error_type, stored_kind
from app.core.check_placement import Placement
from app.core.datetime_utils import utc_now
from app.core.long_reading import takes_a_turn
from app.core.target_origin import masked_error, reads_full_target
from app.core.telemetry import spanned
from app.crud.check_crud import CheckCRUD
from app.crud.failed_result_crud import FailedResultCRUD, FailedRow
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.schemas.failed_result_schema import (
    FailedCheck,
    FailedCheckPage,
    FailedResults,
    FailedResultsQuery,
)
from app.schemas.pagination_schema import build_pagination
from app.services.core._result_error import error_as_read, shortened
from app.services.core.check_core_service import CheckCoreService

# How much of the window one statement reads.
_READ_AT_ONCE = timedelta(days=1)
# The most different errors a viewer's search reads in all.
MAX_ERRORS = 20_000
# The most characters those hold together: each is masked before it is searched.
MAX_ERROR_TEXT = 4_000_000
# The most checks the filters of a search hold.
_MAX_CHECKS = 100_000


@dataclass
class _Found:
    """A check's failed results that match."""

    count: int
    first_at: datetime
    last_at: datetime

    def add(self, row: FailedRow) -> None:
        self.count += row.results
        self.first_at = min(self.first_at, row.first_at)
        self.last_at = max(self.last_at, row.last_at)


def _add(found: dict[UUID, _Found], rows: Iterable[FailedRow]) -> None:
    for row in rows:
        if (each := found.get(row.check_id)) is not None:
            each.add(row)
        else:
            found[row.check_id] = _Found(row.results, row.first_at, row.last_at)


def _shown(row: FailedRow, check: Check) -> str | None:
    """What a viewer reads as the error of each result of `row`."""
    if not row.has_error:
        return None
    error: str | None = row.error
    if error is None:
        return shown_error_type(row.kind)
    metrics: dict[str, object] = {
        "metrics_truncated": row.size_noted,
        "dns": {"nameserver": row.nameserver},
    }
    if row.scripted:
        metrics["synthetic"] = {"error_type": row.script_error_type}
    return masked_error(
        error,
        metrics,
        ran_synthetic=check.ran_synthetic,
        configured=(check.target, check.nameserver),
        error_kind=row.kind,
    )


def _holding(
    rows: Sequence[FailedRow], checks: Mapping[UUID, Check], text: str
) -> list[FailedRow]:
    """The rows whose error, as a viewer reads it, holds `text`, whatever its case."""
    wanted = text.casefold()
    return [
        row
        for row in rows
        if (check := checks.get(row.check_id)) is not None
        and wanted in (_shown(row, check) or "").casefold()
    ]


def _within(rows: Sequence[FailedRow], errors: int, text: int) -> int:
    """How many of the first `rows` are at most `errors`, holding `text` characters."""
    for place, row in enumerate(rows[:errors]):
        text -= len(row.error or "")
        if text < 0:
            return place
    return min(len(rows), errors)


class FailedResultCoreService:
    """Finds failed results."""

    @staticmethod
    @spanned()
    @takes_a_turn
    async def search(
        db: AsyncSession, role: UserRole, asked: FailedResultsQuery
    ) -> FailedResults:
        """The failed results of the last hours that match, by check, the check that
        failed last first."""
        since = utc_now() - timedelta(hours=asked.hours)
        check_ids = None
        if any((asked.agent_id, asked.check_type, asked.tag, asked.search)):
            check_ids = await CheckCRUD.matching_ids(
                db,
                limit=_MAX_CHECKS,
                placement=Placement(),
                agent_id=asked.agent_id,
                check_type=asked.check_type,
                tag=asked.tag,
                search=asked.search,
                search_full_target=reads_full_target(role),
                with_heartbeats=True,
            )
        if asked.error_contains and role == UserRole.VIEWER:
            found, since = await FailedResultCoreService._as_a_viewer_reads(
                db, asked, asked.error_contains, since, check_ids
            )
        else:
            found = await FailedResultCoreService._as_stored(
                db, asked, since, check_ids
            )
        newest_first = sorted(
            found.items(), key=lambda each: (each[1].last_at, each[0]), reverse=True
        )
        first = (asked.page - 1) * asked.per_page
        return FailedResults(
            since=since,
            result_count=sum(each.count for each in found.values()),
            checks=FailedCheckPage.of(
                await FailedResultCoreService._described(
                    db, role, newest_first[first : first + asked.per_page]
                ),
                build_pagination(
                    page=asked.page, per_page=asked.per_page, total=len(found)
                ),
            ),
        )

    @staticmethod
    def _parts(since: datetime) -> list[tuple[datetime, datetime | None]]:
        """The window a day at a time, newest first, so that each statement ends well
        inside its timeout; the newest has no end, for an agent whose clock is fast."""
        parts: list[tuple[datetime, datetime | None]] = []
        until, end = utc_now(), None
        while until > since:
            start = max(since, until - _READ_AT_ONCE)
            parts.append((start, end))
            until = end = start
        return parts

    @staticmethod
    @spanned()
    async def _as_stored(
        db: AsyncSession,
        asked: FailedResultsQuery,
        since: datetime,
        check_ids: list[UUID] | None,
    ) -> dict[UUID, _Found]:
        """What matches, with any text searched in the errors as they are stored."""
        found: dict[UUID, _Found] = {}
        for start, end in FailedResultCoreService._parts(since):
            _add(
                found,
                # n-plus-one: one statement a day of the window, at most eight
                await FailedResultCRUD.count_by_check(
                    db,
                    start,
                    end,
                    error_contains=asked.error_contains,
                    check_ids=check_ids,
                    error_kind=asked.error_kind,
                    error_type=asked.error_type,
                    http_status=asked.http_status,
                ),
            )
        return found

    @staticmethod
    @spanned()
    async def _as_a_viewer_reads(
        db: AsyncSession,
        asked: FailedResultsQuery,
        text: str,
        since: datetime,
        check_ids: list[UUID] | None,
    ) -> tuple[dict[UUID, _Found], datetime]:
        """What matches with `text` searched in each error as a viewer is shown it, and
        since when they were read: at most `MAX_ERRORS` different ones, of
        `MAX_ERROR_TEXT` characters."""
        found: dict[UUID, _Found] = {}
        checks: dict[UUID, Check] = {}
        left, text_left = MAX_ERRORS, MAX_ERROR_TEXT

        async def read(start: datetime, end: datetime | None) -> list[FailedRow]:
            return await FailedResultCRUD.count_by_error(
                db,
                start,
                end,
                limit=left + 1,
                named=list(ERROR_TYPE_SHOWN),
                check_ids=check_ids,
                error_kind=asked.error_kind,
                error_type=asked.error_type,
                http_status=asked.http_status,
            )

        for start, end in FailedResultCoreService._parts(since):
            # n-plus-one: a statement or two a day of the window, at most eight days
            rows = await read(start, end)
            fits = _within(rows, left, text_left)
            if whole := fits == len(rows):
                left -= fits
                text_left -= sum(len(row.error or "") for row in rows)
            else:
                # Every error that came after the first left out is among them.
                since = rows[fits].last_at + timedelta(microseconds=1)
                rows = await read(since, end)
            new = {row.check_id for row in rows} - checks.keys()
            checks |= {
                check.id: check
                for check in await CheckCoreService.get_checks_by_ids(db, list(new))
            }
            _add(found, await asyncio.to_thread(_holding, rows, checks, text))
            if not whole:
                break
        return found, since

    @staticmethod
    @spanned()
    async def _described(
        db: AsyncSession, role: UserRole, found: Sequence[tuple[UUID, _Found]]
    ) -> list[FailedCheck]:
        """These checks, each with the newest of its results that match as `role` reads
        it."""
        checks = {
            check.id: check
            for check in await CheckCoreService.get_checks_by_ids(
                db, [check_id for check_id, _ in found]
            )
        }
        newest = await OutageHistoryCRUD.results_at(
            db, [(check_id, each.last_at) for check_id, each in found]
        )
        described = []
        for check_id, each in found:
            check, result = checks.get(check_id), newest.get((check_id, each.last_at))
            if check is None or result is None:
                # Deleted since it was counted.
                continue
            error = error_as_read(
                result.error,
                check,
                role,
                metrics=result.metrics,
                error_kind=result.error_kind,
            )
            described.append(
                FailedCheck(
                    check_id=check_id,
                    check_name=check.display_name,
                    check_type=check.check_type,
                    count=each.count,
                    first_seen=each.first_at,
                    last_seen=each.last_at,
                    result_id=result.id,
                    error=shortened(error) if error else error,
                    error_kind=stored_kind(result.error_kind),
                    error_type=result.error_type,
                    http_status_code=result.http_status_code,
                )
            )
        return described
