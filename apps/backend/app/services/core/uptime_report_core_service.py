"""
Uptime report core service - uptime, outages and downtime by tag, status page or check.

Uptime is counted as every page counts it (`get_uptime_counts_bulk`: whole hours from the
hourly aggregate, which outlives the results), and outages are the ones what_happened
tells of (`OutageCoreService`), read from the results themselves. So the two may reach
back to different days, and the report says since when it knows of outages.
"""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from statistics import fmean
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.outage_span import OutageSpan
from app.core.percent import shown_percent
from app.crud.check_crud import CheckCRUD
from app.models.enum_model import UptimeGroupBy
from app.schemas.admin_status_page_schema import (
    MAX_FILTER_GROUPS,
    PageFilter,
    page_filter,
)
from app.schemas.pagination_schema import build_pagination
from app.schemas.status_page_schema import StatusPageInDB
from app.schemas.uptime_report_schema import (
    MAX_WORST,
    CheckUptimeFigures,
    UptimeGroup,
    UptimeGroupPage,
    UptimeReport,
    UptimeReportQuery,
)
from app.services.core.aggregate_refresh_core_service import (
    AggregateRefreshCoreService,
)
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.outage_core_service import OutageCoreService
from app.services.core.status_page_core_service import StatusPageCoreService
from app.shared.logger import get_logger

# The most runs of failures a report is made from.
_MAX_RUNS = 20_000
# How many checks one statement counts: each is a parameter, of which it takes 32,767.
_COUNTED_AT_ONCE = 10_000
# The most status pages a report groups by.
_MAX_PAGES = 1_000
_DIGITS = 3

logger = get_logger("luxswirl.services.uptime_report")


@dataclass(frozen=True)
class _Group:
    name: str
    checks: Sequence[UUID]
    id: UUID | None = None


@dataclass
class _Figures:
    """How a check did: `uptime` a percentage, None with no result."""

    uptime: float | None = None
    outages: int = 0
    downtime: float = 0


def _shown(uptime: float | None) -> float | None:
    return None if uptime is None else shown_percent(uptime, _DIGITS)


def _worst_first(uptime: float | None, name: str) -> tuple[float, str]:
    """A sort by uptime, one that is not known last."""
    return (101 if uptime is None else uptime, name)


def _named_ids(items: list[dict[str, Any]]) -> set[UUID]:
    """The checks a status page names, alone and in its groups."""
    named = [each.get("check_id") for each in items if each.get("type") == "check"]
    for each in items:
        named += each.get("checks") or []
    found = set()
    for raw in named:
        try:
            found.add(UUID(str(raw)))
        except ValueError:
            # The page shows nothing for one either.
            logger.warning(
                "Invalid check_id in status page items", extra={"check_id_raw": raw}
            )
    return found


class UptimeReportCoreService:
    """Reports how long checks were up."""

    @staticmethod
    async def report(db: AsyncSession, asked: UptimeReportQuery) -> UptimeReport:
        """Uptime, outages and downtime of each group over the last days, the lowest
        uptime first."""
        now = utc_now()
        since = now - timedelta(days=asked.days)
        checks = await CheckCRUD.list_names_and_tags(db, tag=asked.tag)
        names = {check_id: name for check_id, name, _ in checks}
        if asked.group_by == UptimeGroupBy.TAG:
            tagged: dict[str, list[UUID]] = defaultdict(list)
            for check_id, _, tags in checks:
                for tag in dict.fromkeys(tags):
                    tagged[tag].append(check_id)
            groups = [_Group(tag, of_tag) for tag, of_tag in tagged.items()]
        elif asked.group_by == UptimeGroupBy.STATUS_PAGE:
            groups = await UptimeReportCoreService._pages(db, asked.prefix, names)
        else:
            groups = [_Group(name, [each], each) for each, name in names.items()]
        if asked.prefix:
            start = asked.prefix.casefold()
            groups = [
                group for group in groups if group.name.casefold().startswith(start)
            ]
        ids = {check_id for group in groups for check_id in group.checks}
        # None is every check: naming them all would only be slower.
        some = None if len(ids) == len(names) and asked.tag is None else ids
        figures, known_since = await UptimeReportCoreService._figures(
            db, ids, since, now, asked.days * 24, some
        )
        lines = sorted(
            (
                UptimeReportCoreService._line(
                    group, figures, names, alone=asked.group_by == UptimeGroupBy.CHECK
                )
                for group in groups
            ),
            key=lambda line: _worst_first(line.uptime_percent, line.name),
        )
        first = (asked.page - 1) * asked.per_page
        return UptimeReport(
            since=since,
            outages_known_since=known_since,
            groups=UptimeGroupPage.of(
                lines[first : first + asked.per_page],
                build_pagination(
                    page=asked.page, per_page=asked.per_page, total=len(lines)
                ),
            ),
        )

    @staticmethod
    async def _pages(
        db: AsyncSession, prefix: str | None, names: Mapping[UUID, str]
    ) -> list[_Group]:
        """Each status page and the checks on it, those its filters pick now among
        them."""
        pages, _ = await StatusPageCoreService.list_status_pages(db, limit=_MAX_PAGES)
        start = (prefix or "").casefold()
        return [
            _Group(
                page.name,
                [
                    check_id
                    # n-plus-one: a page's filter groups each have a filter of their own
                    for check_id in await UptimeReportCoreService._checks_on(db, page)
                    if check_id in names
                ],
                page.id,
            )
            for page in pages
            if page.name.casefold().startswith(start)
        ]

    @staticmethod
    async def _checks_on(db: AsyncSession, page: StatusPageInDB) -> set[UUID]:
        """The checks a page shows, its groups' filters read as the page reads them
        (`DashboardRender.get_checks_matching_filter`): each within the page's own, and
        as many as the page resolves."""
        found = _named_ids(page.items)
        of_page = page_filter(page.config) or PageFilter()
        filters = [
            each["filter"] or {}
            for each in page.items
            if each.get("type") == "group" and "filter" in each
        ]
        for each in filters[:MAX_FILTER_GROUPS]:
            agent_id = each.get("agent_id")
            if of_page.agent_id is not None:
                if agent_id and str(agent_id) != str(of_page.agent_id):
                    continue
                agent_id = of_page.agent_id
            # n-plus-one: bounded by MAX_FILTER_GROUPS, each with a filter of its own
            found |= set(
                await CheckResultCoreService.filtered_check_ids(
                    db,
                    agent_id=agent_id,
                    check_type=each.get("check_type"),
                    tags=each.get("tags") or None,
                    exclude_tags=each.get("exclude_tags") or None,
                    page_tags=of_page.tags or None,
                    search=each.get("search"),
                )
            )
        return found

    @staticmethod
    async def _figures(
        db: AsyncSession,
        ids: Collection[UUID],
        since: datetime,
        now: datetime,
        hours: int,
        some: Collection[UUID] | None,
    ) -> tuple[dict[UUID, _Figures], datetime]:
        """How each check of `ids` did, and since when its outages are known. Outages
        are read of `some` checks, or of all."""
        figures = {check_id: _Figures() for check_id in ids}
        if not figures:
            return figures, since
        for some_ids in batched(figures, _COUNTED_AT_ONCE, strict=False):
            # n-plus-one: ten thousand checks a statement
            counts = await CheckResultCoreService.get_uptime_counts_bulk(
                db, list(some_ids), (hours,)
            )
            for check_id, windows in counts.items():
                counted = windows[hours]
                if counted.total:
                    figures[check_id].uptime = 100 * counted.successful / counted.total

        kept_from = max(since, await AggregateRefreshCoreService.results_known_from(db))
        known = await OutageCoreService.begun_since(
            db, kept_from, now, limit=_MAX_RUNS, check_ids=some
        )
        spans = known.by_check
        spans |= await OutageCoreService.down_since_before(db, spans, kept_from, now)
        await UptimeReportCoreService._add_outages(
            db, figures, spans, known.known_since, now
        )
        return figures, known.known_since

    @staticmethod
    async def _add_outages(
        db: AsyncSession,
        figures: Mapping[UUID, _Figures],
        spans: Mapping[UUID, Sequence[OutageSpan]],
        known_since: datetime,
        now: datetime,
    ) -> None:
        """Count each check's outages, and how long they lasted since then."""
        asked = [check_id for check_id in spans if check_id in figures]
        # How a check is now decides only whether one that nothing ended goes on.
        current = await CheckResultCoreService.get_current_results_batch(
            db, [each for each in asked if spans[each][0].until is None]
        )
        for check_id in asked:
            row = current.get(check_id)
            up = None if row is None else bool(row.success)
            of_check = figures[check_id]
            for span in spans[check_id]:
                until = span.reaches(span.state(up), now)
                # One already going on then is counted from then.
                began = max(span.started_at, known_since)
                lasted = until - (known_since if span.began_earlier else began)
                of_check.outages += 1
                of_check.downtime += max(0.0, lasted.total_seconds())

    @staticmethod
    def _line(
        group: _Group,
        figures: Mapping[UUID, _Figures],
        names: Mapping[UUID, str],
        *,
        alone: bool,
    ) -> UptimeGroup:
        of_group = {check_id: figures[check_id] for check_id in group.checks}
        known = [each.uptime for each in of_group.values() if each.uptime is not None]
        worst = sorted(
            (
                (check_id, each)
                for check_id, each in of_group.items()
                if each.uptime is not None and each.uptime < 100
            ),
            key=lambda pair: _worst_first(pair[1].uptime, names[pair[0]]),
        )
        return UptimeGroup(
            name=group.name,
            id=group.id,
            check_count=len(of_group),
            uptime_percent=_shown(fmean(known) if known else None),
            outages=sum(each.outages for each in of_group.values()),
            downtime_seconds=int(sum(each.downtime for each in of_group.values())),
            worst_checks=[
                CheckUptimeFigures(
                    check_id=check_id,
                    check_name=names[check_id],
                    uptime_percent=_shown(each.uptime),
                    outages=each.outages,
                    downtime_seconds=int(each.downtime),
                )
                for check_id, each in ([] if alone else worst[:MAX_WORST])
            ],
        )
