"""
Dashboard rendering — view-model assembly for status-page dashboards.
"""

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.display_settings import current_display_settings
from app.core.latency_limits import minute_degraded, over_limit
from app.core.percent import shown_percent
from app.core.sparkline import sparkline_path
from app.models.enum_model import CheckHealthStatus
from app.schemas.admin_status_page_schema import (
    MAX_FILTER_GROUPS,
    MAX_GROUP_CHECKS,
    MAX_JUDGED_CHECKS,
    PageFilter,
    page_filter,
)
from app.schemas.check_result_schema import (
    CheckUptime,
    RecentCheckResult,
    StatusBarResult,
)
from app.schemas.check_schema import DashboardCheck, SearchText
from app.schemas.status_page_schema import (
    FilterGroupMatch,
    JudgedHealth,
    StatusPageInDB,
)
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)
from app.services.views.status_view_service import StatusViewService
from app.shared.logger import get_logger

if TYPE_CHECKING:
    pass

logger = get_logger("luxswirl.web.services.dashboard")

# The uptime windows a status page shows: 24 hours, 7, 30 and 90 days.
UPTIME_WINDOWS_HOURS = (24, 168, 720, 2160)

# A check's place in a sort by status, ascending: up, no current result, down.
_STATUS_RANK: dict[bool | None, int] = {True: 0, None: 1, False: 2}


def mark_check_runs(rendered_items: list[dict[str, Any]]) -> None:
    """Mark where each run of consecutive check cards opens and closes.

    A run shares one flex row on the public page, so the template opens a row
    at a check whose predecessor is not a check, and closes it at a check
    whose successor is not one. Groups carry no markers.
    """
    types = [item["type"] for item in rendered_items]
    for index, item in enumerate(rendered_items):
        if item["type"] != "check":
            continue
        item["opens_run"] = index == 0 or types[index - 1] != "check"
        item["closes_run"] = index == len(types) - 1 or types[index + 1] != "check"


def named_check(
    named: dict[UUID, DashboardCheck], raw: object
) -> DashboardCheck | None:
    """The row for an item's check id as stored (a UUID string), or None for an
    id that is not a UUID or names no check the read returned."""
    try:
        return named.get(UUID(str(raw)))
    except ValueError:
        return None


def judged_health(check: DashboardCheck) -> JudgedHealth:
    """A row's health, and whether it is degraded."""
    return JudgedHealth(check.latest_status, slow=check.degraded)


def health_counts(judged: Iterable[JudgedHealth]) -> dict[str, int]:
    """How many are up, down and unknown, and how many of those up are slow."""
    judged = list(judged)
    counts = Counter(health.status for health in judged)
    return {
        "up": counts[CheckHealthStatus.UP],
        "down": counts[CheckHealthStatus.DOWN],
        "unknown": counts[CheckHealthStatus.UNKNOWN],
        "slow": sum(health.slow for health in judged),
    }


def overall_health(up: int, down: int, *, slow: int = 0, left_out: bool = False) -> str:
    """A page's or group's verdict from its checks with a current result.

    `unknown` when none has one, `operational` when none of them is down,
    `outage` when all of them are down, `degraded` in between. With none down and
    some of those up slower than their own limit, or late (`slow`), it is `slow`. One that
    leaves checks out (`left_out`) is `no_known_issues`, never `operational`.
    """
    if up + down == 0:
        return "unknown"
    if down == 0 and slow:
        return "slow"
    if down == 0:
        return "no_known_issues" if left_out else "operational"
    if up == 0:
        return "outage"
    return "degraded"


def _filter_of(item: dict[str, Any]) -> dict[str, Any]:
    """A filter group's filter; a listed group's is empty."""
    filter: dict[str, Any] = item.get("filter") or {}
    return filter


def group_dom_id(name: str, nth: int) -> str:
    """The element id of the `nth` group of that name on a page: a group keeps it,
    and with it what a visitor opened or closed, when the items around it change."""
    digest = hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:12]
    return f"group-{digest}-{nth}"


def minute_bars(
    results: Iterable[StatusBarResult | RecentCheckResult],
    now: datetime,
    minutes: int,
    latency_warn_ms: int | None = None,
) -> list[dict[str, Any]]:
    """One check's bars, one a minute for `minutes` back from `now`, newest first.

    A result belongs to the nearest minute, one stamped ahead of `now` to the
    current one. A bar fails when any of its results
    failed, one agent's among several included, and shows the HTTP status of a
    failed one; a minute with no result is unknown. One whose results all passed is
    degraded when any was slower than `latency_warn_ms`.
    """
    by_minute: dict[int, list[StatusBarResult | RecentCheckResult]] = {}
    for result in results:
        minute = max(0, round((now - result.timestamp).total_seconds() / 60))
        by_minute.setdefault(minute, []).append(result)
    bars: list[dict[str, Any]] = []
    for minute in range(minutes):
        ran = by_minute.get(minute, [])
        failed = [result for result in ran if not result.success]
        latencies = [r.latency_ms for r in ran if r.latency_ms is not None]
        bars.append(
            {
                "success": not failed if ran else None,
                "degraded": minute_degraded(
                    ((r.success, r.latency_ms) for r in ran), latency_warn_ms
                ),
                "count": len(ran),
                "avg_latency": (
                    round(sum(latencies) / len(latencies), 1) if latencies else 0
                ),
                "http_status_code": (
                    (failed or ran)[0].http_status_code if ran else None
                ),
                "minutes_ago": minute,
            }
        )
    return bars


class DashboardRender:
    """Dashboard view-model assembly."""

    @staticmethod
    def sort_checks(
        checks: list[DashboardCheck],
        sort_by: str = "manual",
        sort_direction: str = "asc",
    ) -> list[DashboardCheck]:
        """
        Sort checks based on criteria with intelligent secondary sorts.

        Multi-level sorting:
        - Status: up, unknown, down (`desc`: down first); secondary sort by
          latency (fastest first)
        - Latency: secondary sort by status (up first for same latency)
        - Name: secondary sort by status (up first for same name)
        - Uptime: secondary sort by status (up first for same uptime)

        Args:
            checks: Dashboard rows, status included
            sort_by: Sort criteria (manual, name, status, latency, uptime)
            sort_direction: Sort direction (asc, desc)

        Returns:
            Sorted list of checks
        """
        if sort_by == "manual" or not checks:
            return checks  # Keep original order

        reverse = sort_direction == "desc"

        if sort_by == "name":
            # Primary: name, Secondary: status (up first)
            # post-db-filter: sorts by latency / uptime / status, which are computed from results rather than columns on checks
            return sorted(
                checks,
                key=lambda c: (
                    c.display_name.lower() if not reverse else c.display_name.lower(),
                    not (c.latest_success if hasattr(c, "latest_success") else False),
                ),
                reverse=reverse,
            )

        elif sort_by == "status":
            # Primary: status, Secondary: latency (fastest first, either way:
            # the second sort is stable)
            # post-db-filter: sorts by latency / uptime / status, which are computed from results rather than columns on checks
            fastest_first = sorted(checks, key=lambda c: c.latency_ms or 999999)
            return sorted(
                fastest_first,
                key=lambda c: _STATUS_RANK[c.latest_success],
                reverse=reverse,
            )

        elif sort_by == "latency":
            # Primary: latency, Secondary: status (up first)
            # post-db-filter: sorts by latency / uptime / status, which are computed from results rather than columns on checks
            return sorted(
                checks,
                key=lambda c: (
                    (
                        c.latency_ms
                        if hasattr(c, "latency_ms") and c.latency_ms
                        else 999999
                    ),
                    not (c.latest_success if hasattr(c, "latest_success") else False),
                ),
                reverse=reverse,
            )

        elif sort_by == "uptime":
            # Primary: uptime %, Secondary: status (up first)
            # post-db-filter: sorts by latency / uptime / status, which are computed from results rather than columns on checks
            return sorted(
                checks,
                key=lambda c: (
                    # No results in 24 h sorts below any rate, 0 % included.
                    -1.0 if c.uptime_24h is None else c.uptime_24h,
                    not (c.latest_success if hasattr(c, "latest_success") else False),
                ),
                reverse=reverse,
            )

        return checks

    @staticmethod
    async def get_check_details_map(
        db: AsyncSession, check_ids: list[UUID]
    ) -> dict[UUID, DashboardCheck]:
        """
        Get check details with status information for a list of check IDs.

        Args:
            db: Database session
            check_ids: List of check IDs to fetch

        Returns:
            check_id -> its dashboard row
        """
        if not check_ids:
            return {}

        # Get status rows for specific checks only (optimized - no need to fetch all 1000)
        status_rows, _ = await StatusViewService.get_all_checks_status(
            db, check_ids=check_ids, limit=len(check_ids)
        )

        # No second round-trip — see StatusRow.to_dashboard_check.
        return {row.check_id: row.to_dashboard_check() for row in status_rows}

    @staticmethod
    async def get_filtered_checks_with_status(
        db: AsyncSession,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        search: str | None = None,
        limit: int = 1000,
        *,
        search_full_target: bool = False,
    ) -> list[DashboardCheck]:
        """
        Get filtered checks with status information.

        Args:
            db: Database session
            agent_id: Filter by agent_id
            check_type: Filter by check_type
            status: Filter by health (up/down/unknown)
            tags: Filter by tags (overlap with check or agent tags)
            search: Search in check_name or target
            limit: Max results
            search_full_target: Match the search on the whole target, for a reader
                who is shown it, else on its scheme, host and port

        Returns:
            Dashboard rows, status included
        """
        # Use StatusViewService to get checks with status
        status_rows, _ = await StatusViewService.get_all_checks_status(
            db=db,
            agent_id=agent_id,
            check_type=check_type,
            status=status,
            tags=tags,
            search=search,
            search_full_target=search_full_target,
            limit=limit,
        )

        # Get check IDs from status rows
        # No second round-trip — see StatusRow.to_dashboard_check.
        return [row.to_dashboard_check() for row in status_rows]

    @staticmethod
    def extract_check_ids_from_items(items: list[dict[str, Any]]) -> list[UUID]:
        """
        Extract all check IDs from status page items (including nested checks in groups).

        Args:
            items: Status page items array

        Returns:
            List of check UUIDs (invalid UUIDs are filtered out)
        """
        check_ids = []
        for item in items:
            if item.get("type") == "check" and item.get("check_id"):
                check_id_raw = item.get("check_id")
                # Validate and convert to UUID
                try:
                    check_id = (
                        UUID(check_id_raw)
                        if isinstance(check_id_raw, str)
                        else check_id_raw
                    )
                    if isinstance(check_id, UUID):
                        check_ids.append(check_id)
                except ValueError, TypeError, AttributeError:
                    logger.warning(
                        "Invalid check_id in status page items",
                        extra={"check_id_raw": check_id_raw},
                    )
                    continue
            elif item.get("type") == "group" and "checks" in item:
                # Container group with nested checks
                for check_id_raw in item.get("checks", []):
                    try:
                        check_id = (
                            UUID(check_id_raw)
                            if isinstance(check_id_raw, str)
                            else check_id_raw
                        )
                        if isinstance(check_id, UUID):
                            check_ids.append(check_id)
                    except ValueError, TypeError, AttributeError:
                        logger.warning(
                            "Invalid check_id in group checks",
                            extra={"check_id_raw": check_id_raw},
                        )
                        continue
        return check_ids

    @staticmethod
    async def get_checks_matching_filter(
        db: AsyncSession,
        filter: dict[str, Any],
        searched: SearchText | None = None,
        judged: dict[UUID, JudgedHealth] | None = None,
        page: PageFilter | None = None,
    ) -> FilterGroupMatch:
        """
        The checks a filter group shows: at most MAX_GROUP_CHECKS, cut by the
        query's LIMIT, and how many more match. A group cut there shows the checks
        that are down first, then the degraded ones, so none is left out while one
        that is well is shown.
        Its search matches a target's scheme, host and port alone, whoever asks: the
        page shows everyone the same checks, and anyone may read a public one.

        Args:
            db: Database session
            filter: Filter configuration dict with agent_id, check_type, tags,
                exclude_tags, search
            searched: What a search matches, when the caller has read it
            judged: The health read so far past the cuts of the page's groups,
                which this adds to: at most MAX_JUDGED_CHECKS checks in all
            page: The page's own filter, which a check must match too

        Returns:
            The shown dashboard rows, status included, and what is left out
        """
        agent_id = filter.get("agent_id")
        check_type = filter.get("check_type")
        tags = filter.get("tags") or None
        exclude_tags = filter.get("exclude_tags") or None
        search = filter.get("search")
        page = page or PageFilter()
        if page.agent_id is not None:
            if agent_id and str(agent_id) != str(page.agent_id):
                return FilterGroupMatch()
            agent_id = page.agent_id
        status_rows, total = await StatusViewService.get_all_checks_status(
            db=db,
            agent_id=agent_id,
            check_type=check_type,
            tags=tags,
            exclude_tags=exclude_tags,
            search=search,
            searched=searched,
            page_tags=page.tags,
            limit=MAX_GROUP_CHECKS,
        )
        rows = {row.check_id: row.to_dashboard_check() for row in status_rows}
        if total <= len(rows):
            return FilterGroupMatch(checks=list(rows.values()))

        judged = {} if judged is None else judged
        matching = await CheckResultCoreService.filtered_check_ids(
            db,
            agent_id=agent_id,
            check_type=check_type,
            tags=tags,
            exclude_tags=exclude_tags,
            search=search,
            searched=searched,
            page_tags=page.tags,
        )
        unread = [i for i in matching if i not in rows and i not in judged]
        unread = unread[: MAX_JUDGED_CHECKS - len(judged)]
        current = (
            await CheckResultCoreService.get_current_results_batch(db, unread)
            if unread
            else {}
        )
        for check_id in unread:
            result = current.get(check_id)
            if result is None:
                judged[check_id] = JudgedHealth(CheckHealthStatus.UNKNOWN)
            else:
                judged[check_id] = JudgedHealth(
                    CheckHealthStatus.UP if result.success else CheckHealthStatus.DOWN,
                    slow=result.slow_ms is not None or result.late,
                )
        known = judged | {check.id: judged_health(check) for check in rows.values()}

        def least_well(check_id: UUID) -> int:
            """Down first, then degraded, then the rest."""
            health = known.get(check_id)
            if health is None:
                return 2
            return 0 if health.status == CheckHealthStatus.DOWN else 2 - health.slow

        down_first = sorted(matching, key=least_well)[:MAX_GROUP_CHECKS]
        rows |= await DashboardRender.get_check_details_map(
            db, [check_id for check_id in down_first if check_id not in rows]
        )
        checks = [rows[check_id] for check_id in down_first if check_id in rows]
        shown = {check.id for check in checks}
        return FilterGroupMatch(
            checks=checks,
            more=len(matching) - len(checks),
            hidden={
                check_id: known[check_id]
                for check_id in matching
                if check_id in known and check_id not in shown
            },
        )

    @staticmethod
    async def match_filter_groups(
        db: AsyncSession, items: list[dict[str, Any]], page: PageFilter | None
    ) -> dict[int, FilterGroupMatch]:
        """Each filter group's match within the page's own filter, by item index: the
        page's first
        MAX_FILTER_GROUPS filter groups are resolved, and any past them (a page
        stored before the cap) is marked unresolved, so a render's statements
        stop growing at the cap. The checks' names and targets are read once for
        all the groups that search them.
        """
        matches: dict[int, FilterGroupMatch] = {}
        judged: dict[UUID, JudgedHealth] = {}
        searches = sum(
            1 for i in items if i.get("type") == "group" and _filter_of(i).get("search")
        )
        searched = (
            await CheckResultCoreService.get_search_text(db) if searches > 1 else None
        )
        for idx, item in enumerate(items):
            if item.get("type") != "group" or "filter" not in item:
                continue
            if len(matches) >= MAX_FILTER_GROUPS:
                matches[idx] = FilterGroupMatch(resolved=False)
                continue
            # n-plus-one: bounded by MAX_FILTER_GROUPS, not rows; each group
            # carries its own agent/type/tag/search filter with its own LIMIT,
            # so there is no single predicate to batch them into without
            # de-multiplexing the rows back per group.
            matches[idx] = await DashboardRender.get_checks_matching_filter(
                db, _filter_of(item), searched, judged, page
            )
        return matches

    @staticmethod
    async def calculate_checks_uptime_bulk(
        db: AsyncSession,
        check_ids: list[UUID],
        windows_hours: tuple[int, ...] = UPTIME_WINDOWS_HOURS,
    ) -> dict[UUID, CheckUptime]:
        """Each check's uptime percentage in every window of `windows_hours`, and
        its last failure in the shortest of them.

        One count query for all the windows (`get_uptime_counts_bulk`: hourly
        aggregate plus raw edges), and one raw query for the last failures, of the
        checks under 100 % in the shortest window only.

        Returns:
            For each check: `uptime` per window (None with no results in it) and
            `last_failure_at` (None with no failure in the shortest window).
        """
        if not check_ids:
            return {}
        counts = await CheckResultCoreService.get_uptime_counts_bulk(
            db, check_ids, windows_hours
        )
        summaries = {
            check_id: CheckUptime(
                uptime={
                    hours: shown_percent(ok / total * 100, 2) if total else None
                    for hours, (total, ok) in per_window.items()
                }
            )
            for check_id, per_window in counts.items()
        }
        shortest = min(windows_hours)
        failed = [
            check_id
            for check_id, summary in summaries.items()
            if (pct := summary.uptime[shortest]) is not None and pct < 100.0
        ]
        if failed:
            rows = await CheckResultCoreService.get_last_failure_timestamps_bulk(
                db, failed, shortest
            )
            for row in rows:
                summaries[row.check_id] = summaries[row.check_id].model_copy(
                    update={"last_failure_at": row.last_failure_at}
                )
        return summaries

    @staticmethod
    def _get_bucket_size(minutes: int) -> int:
        """
        Determine bucket size based on time range to keep bar count reasonable.
        Always returns a number of bars that renders well visually (~30-90 bars).

        Returns:
            Bucket size in minutes
        """
        if minutes <= 60:
            return 1  # 30-60 bars
        elif minutes <= 240:
            return 5  # 24-48 bars
        elif minutes <= 480:
            return 10  # 24-48 bars
        else:
            return 30  # 48 bars for 24h

    @staticmethod
    async def generate_status_bars_bulk(
        db: AsyncSession,
        check_ids: list[UUID],
        minutes: int = 30,
        *,
        limits: Mapping[UUID, int | None],
    ) -> dict[UUID, list[dict[str, Any]]]:
        """
        Generate status bars for multiple checks using adaptive bucketing.
        For short ranges (<=30m): 1-minute bars.
        For longer ranges: aggregated buckets (5m/10m/30m) via SQL.
        A bar fails when any result in it failed, whatever its size, and is degraded
        when none did and one was over the check's `latency_warn_ms` (`limits`).

        Args:
            db: Database session
            check_ids: List of check UUIDs
            minutes: Number of minutes to show (default 30)

        Returns:
            Dictionary mapping check_id to list of bars
        """
        if not check_ids:
            return {}

        bucket_minutes = DashboardRender._get_bucket_size(minutes)
        num_bars = minutes // bucket_minutes

        if bucket_minutes == 1:
            all_results = await CheckResultCoreService.get_results_for_status_bars_bulk(
                db, check_ids, minutes=minutes + 2
            )
            results_by_check: dict[UUID, list[StatusBarResult]] = {}
            for result in all_results:
                results_by_check.setdefault(result.check_id, []).append(result)
            now = utc_now()
            return {
                check_id: minute_bars(
                    results_by_check.get(check_id, []),
                    now,
                    minutes,
                    limits.get(check_id),
                )
                for check_id in check_ids
            }

        # Bucketed approach for longer ranges — aggregation done in SQL
        all_buckets = await CheckResultCoreService.get_bucketed_status_bars_bulk(
            db,
            check_ids,
            minutes=minutes + bucket_minutes,
            bucket_minutes=bucket_minutes,
        )

        # Read after the buckets, so none starts later than it and each bar has
        # its own.
        now = utc_now()

        # Group by check_id, index by bucket offset
        buckets_by_check: dict[UUID, dict[int, Any]] = {}
        for row in all_buckets:
            check_id = row.check_id
            if check_id not in buckets_by_check:
                buckets_by_check[check_id] = {}
            # Calculate which bar slot this bucket belongs to
            bucket_age_minutes = (now - row.bucket_start).total_seconds() / 60
            bar_index = int(bucket_age_minutes / bucket_minutes)
            if 0 <= bar_index < num_bars:
                buckets_by_check[check_id][bar_index] = row

        bars_map = {}
        for check_id in check_ids:
            check_buckets = buckets_by_check.get(check_id, {})
            bars = []
            for bar_idx in range(num_bars):
                bucket = check_buckets.get(bar_idx)
                if bucket:
                    total = (bucket.success_count or 0) + (bucket.fail_count or 0)
                    has_failure = (bucket.fail_count or 0) > 0
                    bars.append(
                        {
                            "success": not has_failure if total > 0 else None,
                            "degraded": not has_failure
                            and over_limit(bucket.max_latency, limits.get(check_id)),
                            "count": total,
                            "avg_latency": float(bucket.avg_latency or 0),
                            "http_status_code": bucket.http_status_code,
                            "minutes_ago": bar_idx * bucket_minutes,
                        }
                    )
                else:
                    bars.append(
                        {
                            "success": None,
                            "degraded": False,
                            "count": 0,
                            "avg_latency": 0,
                            "http_status_code": None,
                            "minutes_ago": bar_idx * bucket_minutes,
                        }
                    )
            bars_map[check_id] = bars
        return bars_map

    @staticmethod
    async def build_dashboard_context(
        db: AsyncSession,
        status_page: StatusPageInDB,
    ) -> dict[str, Any]:
        """
        Build complete context for rendering dashboard items.
        Consolidates all the data fetching logic that was scattered in routers.

        Args:
            db: Database session
            status_page: The status page being rendered

        Returns:
            Dictionary with check_details_map, all_agents, all_types, filter_group_matches
        """
        # Get check IDs from dashboard items
        check_ids = DashboardRender.extract_check_ids_from_items(status_page.items)
        logger.info(
            "Extracted check IDs from items",
            extra={"count": len(check_ids), "check_ids": [str(c) for c in check_ids]},
        )

        # Get check details with status
        check_details_map_uuid = await DashboardRender.get_check_details_map(
            db, check_ids
        )
        logger.info(
            "Got checks in details map",
            # post-db-filter: log field: the map is the page's rendered checks
            extra={"count": len(check_details_map_uuid)},
        )

        # Convert UUID keys to strings for template lookup (items JSON stores UUIDs as strings)
        check_details_map = {
            str(uuid_key): check for uuid_key, check in check_details_map_uuid.items()
        }

        # Get all agents and types for dropdowns
        all_agents = await AgentCoreService.get_admitted_agents(db)
        all_types = await CheckCoreService.get_distinct_check_types(db)

        # Build filter group matches and container group sorted checks
        matches = await DashboardRender.match_filter_groups(
            db, status_page.items, page_filter(status_page.config)
        )
        filter_group_matches: dict[int, FilterGroupMatch] = {}
        container_group_sorted_checks = {}

        for idx, item in enumerate(status_page.items):
            if item.get("type") == "group":
                sort_by = item.get("sort_by", "manual")
                sort_direction = item.get("sort_direction", "asc")

                if "filter" in item:
                    match = matches[idx]
                    filter_group_matches[idx] = replace(
                        match,
                        checks=DashboardRender.sort_checks(
                            match.checks, sort_by, sort_direction
                        ),
                    )

                elif "checks" in item and sort_by != "manual":
                    # Container group with non-manual sorting
                    check_ids_str = item.get("checks", [])
                    check_objects = []
                    for check_id_str in check_ids_str:
                        if check_id_str in check_details_map:
                            check_objects.append(check_details_map[check_id_str])

                    # Apply sorting
                    sorted_checks = DashboardRender.sort_checks(
                        check_objects, sort_by, sort_direction
                    )
                    # Store sorted check IDs, then the ones the map cannot describe
                    # (an archived agent's check): the editor draws every check a
                    # group names, since a reorder saves the group as drawn.
                    container_group_sorted_checks[idx] = [
                        str(c.id) for c in sorted_checks
                    ] + [c for c in check_ids_str if c not in check_details_map]

        return {
            "check_details_map": check_details_map,
            "all_agents": all_agents,
            "all_types": all_types,
            "filter_group_matches": filter_group_matches,
            "container_group_sorted_checks": container_group_sorted_checks,
            "max_filter_groups": MAX_FILTER_GROUPS,
        }

    @staticmethod
    def format_time_range_label(minutes: int) -> str:
        """Convert minutes to a human-readable label (e.g., 30 -> '30m', 60 -> '1h')."""
        labels = {30: "30m", 60: "1h", 120: "2h", 240: "4h", 480: "8h", 1440: "24h"}
        return labels.get(minutes, f"{minutes}m")

    @staticmethod
    async def render_public_dashboard(
        db: AsyncSession,
        status_page: StatusPageInDB,
        time_range_minutes: int = 30,
    ) -> dict[str, Any]:
        """
        Render public dashboard with all checks and stats.

        Every check the items name, alone or in a container group, is read in
        one `get_check_details_map`, so the statements a request runs do not
        grow with the checks on the page; a dynamic group reads its own filter,
        for the page's first MAX_FILTER_GROUPS of them, each cut at
        MAX_GROUP_CHECKS (`match_filter_groups`).

        Args:
            db: Database session
            status_page: The status page being rendered
            time_range_minutes: Number of minutes for status bars (default 30)

        Returns:
            Dictionary with rendered dashboard data
        """
        # PHASE 1: every named check in one read, then each item's checks from it
        named_ids = list(
            dict.fromkeys(
                DashboardRender.extract_check_ids_from_items(status_page.items)
            )
        )
        named = await DashboardRender.get_check_details_map(db, named_ids)

        matches = await DashboardRender.match_filter_groups(
            db, status_page.items, page_filter(status_page.config)
        )
        check_map: dict[str, DashboardCheck] = {}
        items_with_checks: list[tuple[dict[str, Any], list[str], FilterGroupMatch]] = []
        listed = FilterGroupMatch()

        for idx, item in enumerate(status_page.items):
            item_type = item.get("type")

            if item_type == "check":
                check = named_check(named, item.get("check_id"))
                if check:
                    check_map[str(check.id)] = check
                    items_with_checks.append((item, [str(check.id)], listed))

            elif item_type == "group":
                group_checks: list[DashboardCheck] = []
                match = matches.get(idx, listed)
                if "filter" in item:
                    group_checks = match.checks
                elif "checks" in item:
                    group_checks = [
                        check
                        for raw in item.get("checks", [])
                        if (check := named_check(named, raw))
                    ]

                # Add to check_map (use string keys for template lookup)
                group_check_ids = []
                for check in group_checks:
                    check_id_str = str(check.id)
                    check_map[check_id_str] = check
                    group_check_ids.append(check_id_str)

                items_with_checks.append((item, group_check_ids, match))

        # PHASE 2: Bulk calculate stats for ALL checks (5 queries total instead of 5*N)
        # Convert string keys to UUID objects for bulk queries
        all_check_ids_uuid = [
            UUID(check_id_str) if isinstance(check_id_str, str) else check_id_str
            for check_id_str in check_map
        ]
        maintenance = await MaintenanceWindowCoreService.announced(
            db, all_check_ids_uuid
        )

        if all_check_ids_uuid:
            # Every uptime window and the last failure, in at most 4 queries.
            uptime_map = await DashboardRender.calculate_checks_uptime_bulk(
                db, all_check_ids_uuid
            )
            no_results = CheckUptime(uptime=dict.fromkeys(UPTIME_WINDOWS_HOURS))

            # Bulk status bars (1 query)
            bars_map = await DashboardRender.generate_status_bars_bulk(
                db,
                all_check_ids_uuid,
                minutes=time_range_minutes,
                limits={
                    check.id: check.latency_warn_ms for check in check_map.values()
                },
            )

            # Attach stats to check objects
            # check_map has string keys, but bulk methods return UUID keys - convert for lookup
            for check_id_str, check in list(check_map.items()):
                check_id_uuid = (
                    UUID(check_id_str)
                    if isinstance(check_id_str, str)
                    else check_id_str
                )

                summary = uptime_map.get(check_id_uuid, no_results)

                bars = bars_map.get(check_id_uuid, [])
                # replace(), not setattr: DashboardCheck is frozen, so the stats
                # produce a NEW row rather than being written onto the old one.
                check_map[check_id_str] = replace(
                    check,
                    uptime_24h=summary.uptime[24],
                    uptime_7d=summary.uptime[168],
                    uptime_30d=summary.uptime[720],
                    uptime_90d=summary.uptime[2160],
                    last_failure_at=summary.last_failure_at,
                    # Built newest first; the card draws them oldest first
                    # (left to right in time), in the order handed to it.
                    minute_bars=bars[::-1],
                    # The card renders this path; it is not the template's to compute.
                    sparkline_path=sparkline_path(bars),
                )

        # PHASE 3: Build rendered items
        rendered_items: list[dict[str, Any]] = []
        groups_named: Counter[str] = Counter()

        for item, check_ids, match in items_with_checks:
            item_type = item.get("type")

            if item_type == "check":
                check = check_map.get(check_ids[0])
                if check:
                    rendered_items.append({"type": "check", "check": check})

            elif item_type == "group":
                group_name = item.get("name", "Unnamed Group")
                group_checks = [check_map[cid] for cid in check_ids if cid in check_map]

                # Apply sorting if configured
                sort_by = item.get("sort_by", "manual")
                sort_direction = item.get("sort_direction", "asc")
                group_checks = DashboardRender.sort_checks(
                    group_checks, sort_by, sort_direction
                )

                # The group header shows its counts; the card renders them
                # rather than filtering the list itself.
                # Those it leaves out count too, as far as their health was read.
                group_counts = health_counts(
                    [*map(judged_health, group_checks), *match.hidden.values()]
                )
                rendered_items.append(
                    {
                        "type": "group",
                        "name": group_name,
                        "dom_id": group_dom_id(
                            str(group_name), groups_named[str(group_name)]
                        ),
                        "collapsed": item.get("collapsed") is True,
                        "checks": group_checks,
                        "total": len(group_checks) + match.more,
                        **group_counts,
                        "status": overall_health(
                            group_counts["up"],
                            group_counts["down"],
                            slow=group_counts["slow"],
                            left_out=match.left_out,
                        ),
                        "sort_by": sort_by,
                        "sort_direction": sort_direction,
                        # A filter group's matches past MAX_GROUP_CHECKS, and
                        # whether the page resolved it at all (a group past
                        # MAX_FILTER_GROUPS is drawn with a note instead).
                        "more": match.more,
                        "resolved": match.resolved,
                        "max_filter_groups": MAX_FILTER_GROUPS,
                    }
                )
                groups_named[str(group_name)] += 1

        # Overall stats, each check counted once however many items show it. A check with no current result (none yet, disabled,
        # silent) is unknown: it is counted on its own and left out of the
        # up/down ratio, since nothing says it is failing. A check a cut group
        # leaves out counts as its health was read.
        health = {
            check_id: judged
            for _, _, match in items_with_checks
            for check_id, judged in match.hidden.items()
        } | {check.id: judged_health(check) for check in check_map.values()}
        left_out = any(match.left_out for _, _, match in items_with_checks)
        total_checks = len(health)
        counts = health_counts(health.values())
        checks_up, checks_down = counts["up"], counts["down"]
        known = checks_up + checks_down
        overall_status = overall_health(
            checks_up, checks_down, slow=counts["slow"], left_out=left_out
        )
        overall_uptime = shown_percent(checks_up / known * 100, 1) if known else None

        bucket_size = DashboardRender._get_bucket_size(time_range_minutes)
        num_bars = time_range_minutes // bucket_size

        mark_check_runs(rendered_items)

        return {
            "maintenance": maintenance,
            "time_zone": current_display_settings().timezone,
            "overall_status": overall_status,
            "overall_uptime": overall_uptime,
            "total_checks": total_checks,
            "checks_up": checks_up,
            "checks_down": checks_down,
            "checks_unknown": counts["unknown"],
            "checks_slow": counts["slow"],
            "left_out": left_out,
            "rendered_items": rendered_items,
            "time_range_minutes": time_range_minutes,
            "time_range_label": DashboardRender.format_time_range_label(
                time_range_minutes
            ),
            "num_bars": num_bars,
            "bucket_minutes": bucket_size,
        }
