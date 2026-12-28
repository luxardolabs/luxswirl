"""
Admin check result core service - a check's results as the admin API serves them.

Each method takes the caller's role and first proves the check exists (404).
A viewer reads every `error` with its credentials masked, as a check's target
is, and never a result's `response_data`: what a monitored service answered, or a
heartbeat's job said as it failed, can hold anything. Of `metrics`, a
viewer reads only the sections the web UI's detail panel shows, every string
in them masked: an HTTP or JSON check's metrics also carry every response header the
monitored service sent (a session cookie among them). A DNS check's
nameserver is cut to its origin (`masked_metrics`), as the check's own is,
and so is every place an `error` quotes it or the check's target
(`masked_error`). A synthetic run's error is read as the type of what failed
alone, and its metrics as figures alone: its text is about pages the script
(which a viewer is not shown) opened, and a URL's path there can be a
credential. A run is synthetic when its check is or ever was synthetic, or
its metrics carry a synthetic section, whatever the check's type is now.
"""

import json
import math
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.admin_openapi import ADMIN_API_PREFIX
from app.core.check_failure import stored_kind
from app.core.clock_lead import RESULT_CLOCK_TOLERANCE
from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException, ValidationException
from app.core.history_window import bucket_width
from app.core.percent import shown_percent
from app.core.target_origin import (
    bucket_error,
    is_synthetic_result,
    masked_error,
    masked_metrics,
)
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import UserRole
from app.schemas.admin_check_result_schema import (
    AdminCheckResult,
    AdminCheckResultDetail,
    AdminResultArtifact,
    CheckHistory,
    CheckHistoryPoint,
    CheckResultPage,
    CheckSummary,
)
from app.schemas.check_artifact_schema import CheckArtifactContent
from app.schemas.pagination_schema import build_pagination
from app.services.core.artifact_core_service import (
    NO_LONGER_KEPT,
    ArtifactCoreService,
)
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService

# The window a results page reads when none is given, and the widest allowed.
DEFAULT_WINDOW = timedelta(hours=24)
MAX_WINDOW = timedelta(days=31)
# How far back a history or summary reads.
MAX_HOURS = 720
_LATE = timedelta(minutes=5)


def _metrics(raw: str | None) -> dict[str, Any] | None:
    """The stored JSON text as a dict; anything else reads as none."""
    if not raw:
        return None
    try:
        decoded = json.loads(raw)
    except ValueError:
        return None
    return dict(decoded) if isinstance(decoded, dict) else None


# The metrics sections the detail panel shows; of `response`, only the
# certificate.
_VIEWER_SECTIONS = ("dns", "mysql", "postgres", "synthetic")


def _viewer_metrics(metrics: dict[str, Any] | None) -> dict[str, Any] | None:
    """What of `metrics` a viewer reads: the panel's sections, masked."""
    if not metrics:
        return metrics
    shown: dict[str, Any] = {
        key: metrics[key] for key in _VIEWER_SECTIONS if key in metrics
    }
    response = metrics.get("response")
    if isinstance(response, dict) and "ssl_certificate" in response:
        shown["response"] = {"ssl_certificate": response["ssl_certificate"]}
    return masked_metrics(shown)


# The earliest moment a window may name: no result predates it, and a window's
# arithmetic near year 1 (24 hours before it, a zone's offset) leaves the calendar.
EARLIEST = datetime(1970, 1, 1, tzinfo=UTC)


def _utc(moment: datetime, name: str) -> datetime:
    """`moment` (`since` or `until`) as an aware UTC time, a naive one taken to be
    UTC; refused when it lies before 1970 or its zone moves it off the calendar."""
    try:
        aware = (
            moment.replace(tzinfo=UTC)
            if moment.tzinfo is None
            else moment.astimezone(UTC)
        )
    except OverflowError:
        raise ValidationException(f"`{name}` is out of range") from None
    if aware < EARLIEST:
        raise ValidationException(f"`{name}` must be in 1970 or later")
    return aware


def _window(since: datetime | None, hours: int) -> tuple[datetime, timedelta]:
    """Where a history or summary starts, and its length: `since`,
    which takes the place of `hours`, or that many hours ago.

    Raises:
        ValidationException: `since` is not in the last MAX_HOURS hours
    """
    now = utc_now()
    if since is None:
        return now - timedelta(hours=hours), timedelta(hours=hours)
    start = _utc(since, "since")
    # A caller reckons "30 days ago" a moment before it is read here.
    if not timedelta(0) < now - start <= timedelta(hours=MAX_HOURS) + _LATE:
        raise ValidationException(
            f"`since` must be in the past, at most {MAX_HOURS // 24} days ago"
        )
    return start, now - start


def _whole_hours(window: timedelta) -> int:
    return math.ceil(window / timedelta(hours=1))


class AdminCheckResultCoreService:
    """Read a check's results, one result, its history and its summary."""

    @staticmethod
    def _error(
        error: str | None,
        role: UserRole,
        check: Check,
        metrics: object,
        error_kind: str | None,
    ) -> str | None:
        """`error` as `role` reads it; `metrics` and `error_kind` are its
        result's."""
        if role != UserRole.VIEWER:
            return error
        return masked_error(
            error,
            metrics,
            ran_synthetic=check.ran_synthetic,
            configured=(check.target, check.nameserver),
            error_kind=error_kind,
        )

    @staticmethod
    def _result(row: CheckResult, role: UserRole, check: Check) -> AdminCheckResult:
        """`row`, a result of `check`, as `role` reads it."""
        metrics = _metrics(row.metrics)
        return AdminCheckResult(
            id=row.id,
            check_id=row.check_id,
            agent_id=row.agent_id,
            timestamp=row.timestamp,
            success=row.success,
            latency_ms=row.latency_ms,
            error=AdminCheckResultCoreService._error(
                row.error, role, check, metrics, row.error_kind
            ),
            error_type=row.error_type,
            error_kind=stored_kind(row.error_kind),
            http_status_code=row.http_status_code,
            http_response_time_ms=row.http_response_time_ms,
            metrics=_viewer_metrics(metrics) if role == UserRole.VIEWER else metrics,
        )

    @staticmethod
    async def list_results(
        db: AsyncSession,
        role: UserRole,
        check_id: UUID,
        *,
        since: datetime | None,
        until: datetime | None,
        success: bool | None = None,
        page: int,
        per_page: int,
    ) -> CheckResultPage:
        """One page of the check's results in [since, until], newest first: the
        failed ones alone with `success` False, the passed ones with True.

        `until` defaults to now and `since` to 24 hours before it; the window
        must run forward, span at most 31 days and start in 1970 or later.
        With no `until` the page also holds the results a fast agent clock
        stamped ahead of now, as far as a report's are stored
        (`RESULT_CLOCK_TOLERANCE`), as the summary counts them.
        """
        check = await CheckCoreService.get_check_by_id(db, check_id)
        end = _utc(until, "until") if until is not None else utc_now()
        start = _utc(since, "since") if since is not None else end - DEFAULT_WINDOW
        if start >= end:
            raise ValidationException("`since` must be before `until`")
        if end - start > MAX_WINDOW:
            raise ValidationException("The window spans at most 31 days")
        if until is None:
            end += RESULT_CLOCK_TOLERANCE
        page = max(1, page)
        rows, total = await CheckResultCoreService.list_results_page(
            db,
            check_id,
            start,
            end,
            success=success,
            skip=(page - 1) * per_page,
            limit=per_page,
        )
        return CheckResultPage.of(
            [AdminCheckResultCoreService._result(row, role, check) for row in rows],
            build_pagination(page=page, per_page=per_page, total=total),
        )

    @staticmethod
    async def get_result(
        db: AsyncSession, role: UserRole, check_id: UUID, result_id: UUID
    ) -> AdminCheckResultDetail:
        """One result of the check, whole; one of another check is not found."""
        check = await CheckCoreService.get_check_by_id(db, check_id)
        row = await CheckResultCoreService.get_result_of_check(db, check_id, result_id)
        if row is None:
            raise NotFoundException(f"Check {check_id} has no result {result_id}")
        # A synthetic run's screenshots and traces are an editor's.
        hidden = role == UserRole.VIEWER and is_synthetic_result(
            row.metrics, row.error, ran_synthetic=check.ran_synthetic
        )
        artifacts = (
            []
            if hidden
            else await CheckResultCoreService.get_artifacts_for_result(
                db, check_id, row.id, row.timestamp
            )
        )
        return AdminCheckResultDetail(
            **AdminCheckResultCoreService._result(row, role, check).model_dump(),
            response_data=None if role == UserRole.VIEWER else row.response_data,
            artifacts=[
                AdminResultArtifact(
                    **artifact.model_dump(),
                    content_path=(
                        None
                        if role == UserRole.VIEWER
                        else AdminCheckResultCoreService.content_path(
                            check_id, result_id, artifact.id
                        )
                    ),
                )
                for artifact in artifacts
            ],
        )

    @staticmethod
    def content_path(check_id: UUID, result_id: UUID, artifact_id: UUID) -> str:
        """Where the admin API serves an artifact's bytes."""
        return (
            f"{ADMIN_API_PREFIX}checks/{check_id}/results/{result_id}"
            f"/artifacts/{artifact_id}"
        )

    @staticmethod
    async def get_artifact(
        db: AsyncSession, check_id: UUID, result_id: UUID, artifact_id: UUID
    ) -> CheckArtifactContent:
        """An artifact with its bytes, read only through the result that produced it
        and that result's own check. An editor's: it records the pages a check drove,
        and bytes cannot be masked; the route and the tool hold to that."""
        await CheckCoreService.get_check_by_id(db, check_id)
        row = await CheckResultCoreService.get_result_of_check(db, check_id, result_id)
        if row is None:
            raise NotFoundException(f"Check {check_id} has no result {result_id}")
        listed = await CheckResultCoreService.get_artifacts_for_result(
            db, check_id, row.id, row.timestamp
        )
        found = (
            await ArtifactCoreService.get_artifact_content(db, artifact_id)
            if any(artifact.id == artifact_id for artifact in listed)
            else None
        )
        if found is None:
            raise NotFoundException(
                f"Result {result_id} has no artifact {artifact_id}. {NO_LONGER_KEPT}"
            )
        return found

    @staticmethod
    async def history(
        db: AsyncSession,
        role: UserRole,
        check_id: UUID,
        hours: int,
        *,
        since: datetime | None = None,
        max_points: int | None = None,
    ) -> CheckHistory:
        """The check's results since `since`, or over the last `hours`, bucketed as
        the panel draws them, or wider so that they are at most `max_points`."""
        check = await CheckCoreService.get_check_by_id(db, check_id)
        start, window = _window(since, hours)
        width = bucket_width(window, max_points)
        rows = await CheckResultCoreService.get_bucketed_history(
            db, check_id, hours, since=start, width=width
        )
        return CheckHistory(
            check_id=check_id,
            hours=_whole_hours(window),
            since=start,
            bucket_seconds=int(width.total_seconds()),
            points=[
                CheckHistoryPoint(
                    bucket_time=row.bucket_time,
                    success=row.success,
                    latency_ms=row.latency_ms,
                    error=bucket_error(
                        row.errors,
                        row.metrics,
                        size_noted=row.size_noted,
                        nameservers=row.nameservers,
                        error_kinds=row.error_kinds,
                        masked=role == UserRole.VIEWER,
                        ran_synthetic=check.ran_synthetic,
                        configured=(check.target, check.nameserver),
                    ),
                )
                for row in rows
            ],
        )

    @staticmethod
    async def summary(
        db: AsyncSession,
        role: UserRole,
        check_id: UUID,
        hours: int,
        *,
        since: datetime | None = None,
    ) -> CheckSummary:
        """The check's results since `since`, or over the last `hours`, counted, and
        its latest."""
        check = await CheckCoreService.get_check_by_id(db, check_id)
        start, window = _window(since, hours)
        stats = await CheckResultCoreService.get_check_detail_stats(
            db, check_id, hours, since=start
        )
        latest = await CheckResultCoreService.get_latest_result_row(db, check_id)
        total = int(stats.total or 0)
        successful = int(stats.successful or 0)
        return CheckSummary(
            check_id=check_id,
            hours=_whole_hours(window),
            since=start,
            total=total,
            successful=successful,
            uptime_percent=(
                shown_percent(successful / total * 100, 3) if total else None
            ),
            avg_latency_ms=stats.avg_latency,
            min_latency_ms=stats.min_latency,
            max_latency_ms=stats.max_latency,
            latest=(
                AdminCheckResultCoreService._result(latest, role, check)
                if latest
                else None
            ),
        )
