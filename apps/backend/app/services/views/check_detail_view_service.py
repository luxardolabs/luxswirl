"""
Check detail service - provides detailed check information for side panel.
"""

import copy
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException
from app.core.latency_limits import minute_degraded, over_limit
from app.core.percent import shown_percent
from app.core.ssl_expiry import ssl_expiry_fields
from app.core.synthetic_timings import build_synthetic_view
from app.core.target_origin import (
    bucket_error,
    masked_error,
    masked_metrics,
    reads_full_target,
)
from app.models.enum_model import CheckType, UserRole
from app.schemas.check_result_schema import CheckRun, RecentCheckResult
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.heartbeat_core_service import span_text
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.services.views._heartbeat_address import address_calls
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.services.check_detail")


# The certificate card's classes and label for each ssl_expiry_fields state. An
# unreadable expiry is grey "Unknown", never the green of a valid certificate.
SSL_CERT_TONES: dict[str, dict[str, str]] = {
    "expired": {
        "card": "bg-red-500/10 border-red-500/30",
        "text": "text-red-400",
        "badge": "bg-red-600/20 text-red-300",
        "label": "Expired",
    },
    "critical": {
        "card": "bg-orange-500/10 border-orange-500/30",
        "text": "text-orange-400",
        "badge": "bg-orange-600/20 text-orange-300",
        "label": "Critical",
    },
    "soon": {
        "card": "bg-yellow-500/10 border-yellow-500/30",
        "text": "text-yellow-400",
        "badge": "bg-yellow-600/20 text-yellow-300",
        "label": "Expiring Soon",
    },
    "valid": {
        "card": "bg-green-500/5 border-green-500/20",
        "text": "text-green-400",
        "badge": "bg-green-600/20 text-green-300",
        "label": "Valid",
    },
    "unknown": {
        "card": "bg-slate-500/10 border-slate-500/30",
        "text": "text-slate-300",
        "badge": "bg-slate-600/20 text-slate-300",
        "label": "Unknown",
    },
}


# Every key of the agent's own the certificate card reads.
CERTIFICATE_PANEL_DEFAULTS: dict[str, Any] = {
    "expiration_date": None,
    "subject": None,
    "issuer": None,
}


# What the panel says of a run that has no screenshot and no trace.
_NO_RECORDINGS_OF_A_PASS = (
    "No screenshot or trace is kept for this run. Of the runs that passed, only the "
    "check's newest keeps them, and a run given a secret records none."
)
_NO_RECORDINGS_OF_A_FAILURE = (
    "This run has no screenshot or trace: the browser could record none, the run was "
    "given a secret, or they are older than the Artifacts Retention setting."
)


# Every key the synthetic panel reads, with what "not reported" looks like.
SYNTHETIC_PANEL_DEFAULTS: dict[str, Any] = {
    "status": "unknown",
    "steps": [],
    "console_errors": [],
    "request_failures": [],
    "browser_timing": {},
    "total_execution_time_ms": None,
    "track_durations": {},
    "track_timings": {},
}


# Every key the DNS card reads. The agent sets the answer's flags, TTL and
# records only when an answer came back, and the canonical name only when it
# came through a CNAME (apps/agent/app/checks/dns.py).
DNS_PANEL_DEFAULTS: dict[str, Any] = {
    "target_domain": None,
    "record_type": None,
    "nameserver": None,
    "port": None,
    "ttl": None,
    "record_count": 0,
    "records": [],
    "canonical_name": None,
    "authoritative": None,
    "truncated": None,
    "recursion_desired": None,
    "recursion_available": None,
}

# Every key the MySQL and PostgreSQL cards read.
DATABASE_PANEL_DEFAULTS: dict[str, Any] = {
    "host": None,
    "port": None,
    "database": None,
    "query": None,
    "connection_latency_ms": None,
    "query_latency_ms": None,
    "row_count": None,
    "columns": [],
    "error_type": None,
}

# The metric sections the panel draws a card for, with the keys each reads.
PANEL_SECTION_DEFAULTS: dict[str, dict[str, Any]] = {
    "synthetic": SYNTHETIC_PANEL_DEFAULTS,
    "dns": DNS_PANEL_DEFAULTS,
    "mysql": DATABASE_PANEL_DEFAULTS,
    "postgres": DATABASE_PANEL_DEFAULTS,
}


def _complete_section(section: dict[str, Any], defaults: dict[str, Any]) -> None:
    """Give a metric `section` every key its card reads, in the shape it reads
    it: a key the result did not report, or a list or mapping sent as anything
    else (a number, text), is read as one that reported nothing."""
    for key, empty in defaults.items():
        value = section.get(key)
        if value is None or (
            isinstance(empty, list | dict) and not isinstance(value, type(empty))
        ):
            section[key] = copy.copy(empty)


def _complete_synthetic(synthetic: dict[str, Any]) -> None:
    """Give `synthetic` every key the panel reads, in the shape it reads it
    (`_complete_section`); the script writes these fields itself."""
    _complete_section(synthetic, SYNTHETIC_PANEL_DEFAULTS)
    # Each failed request is drawn as its URL and its failure: keep the items in
    # the agent's shape, each with both.
    synthetic["request_failures"] = [
        {"url": item.get("url", ""), "failure": item.get("failure", "")}
        for item in synthetic["request_failures"]
        if isinstance(item, dict)
    ]


def _complete_certificate(
    metrics: dict[str, Any], *, warning_days: int, critical_days: int
) -> None:
    """Give the certificate in `metrics["response"]` every key its card reads. A
    response or a certificate that is no mapping reported nothing: it is taken
    out, and no card is drawn for it."""
    response = metrics.get("response")
    if not isinstance(response, dict):
        metrics.pop("response", None)
        return
    cert = response.get("ssl_certificate")
    if not isinstance(cert, dict) or not cert:
        response.pop("ssl_certificate", None)
        return
    _complete_section(cert, CERTIFICATE_PANEL_DEFAULTS)
    # The panel renders the raw notAfter string trimmed; trim it here so the
    # template only renders.
    expiry = cert["expiration_date"]
    cert["expiration_display"] = str(expiry)[:20] if expiry else "Unknown"
    cert.update(
        ssl_expiry_fields(
            expiry, warning_days=warning_days, critical_days=critical_days
        )
    )
    cert["tone"] = SSL_CERT_TONES[cert["state"]]


class ResultProxy:
    """One bucket of history, shaped like a result for the panel's template."""

    def __init__(
        self,
        timestamp: datetime,
        success: bool | None,
        latency_ms: float | None,
        error: str | None,
        metrics: dict[str, Any] | str | None,
        check_id: UUID | None = None,
    ) -> None:
        self.timestamp = timestamp
        self.success = success
        self.latency_ms = latency_ms
        self.error = error
        self._metrics = metrics
        self.check_id = check_id

    def get_metrics(self) -> dict[str, Any]:
        """The bucket's metrics as a dict; JSON text is decoded, junk is {}."""
        if not self._metrics:
            return {}
        if isinstance(self._metrics, str):
            try:
                decoded = json.loads(self._metrics)
            except json.JSONDecodeError, TypeError:
                return {}
            return decoded if isinstance(decoded, dict) else {}
        return self._metrics


def build_check_urls(request: Request, check_id: UUID, hours: int) -> dict[str, str]:
    """Finished hrefs for one check's panel actions, resolved by route NAME.

    .path, not str(): url_for returns an absolute url from the request's scheme/host,
    which behind TLS-terminating nginx can emit http:// into an https:// page.
    """

    def u(name: str, **kw: object) -> str:
        return str(request.url_for(name, **kw).path)

    return {
        "toggle": u("checks.toggle", check_id=check_id),
        "detail": f"{u('checks.show', check_id=check_id)}?hours={hours}",
        # The range selector posts its own ?hours=, so it needs the bare path.
        "detail_base": u("checks.show", check_id=check_id),
        "clone_form": u("checks.clone_form", check_id=check_id),
        "run": u("checks.run", check_id=check_id),
        "dependents": u("check_dependents.index", check_id=check_id),
        "edit_form": u("checks.edit", check_id=check_id),
        "delete": u("checks.delete", check_id=check_id),
    }


class CheckDetailViewService:
    """Service for check detail data."""

    @staticmethod
    async def _chosen_run(
        db: AsyncSession, check_id: UUID, result_id: UUID | None
    ) -> RecentCheckResult | None:
        """The run `result_id` of the check, when one is chosen.

        Raises:
            NotFoundException: No run of this check has that id, whatever another has
        """
        if result_id is None:
            return None
        row = await CheckResultCoreService.get_result_of_check(db, check_id, result_id)
        if row is None:
            raise NotFoundException("This check has no such run")
        return RecentCheckResult.model_validate(row)

    @staticmethod
    async def _run_artifacts(
        db: AsyncSession, request: Request, check_id: UUID, run: RecentCheckResult
    ) -> list[dict[str, Any]]:
        """The run's screenshots and traces, each with its finished links."""
        return [
            {
                "artifact_type": artifact.artifact_type,
                "filename": artifact.filename,
                # The aware datetime, formatted at the edge by the
                # format_datetime filter so it lands in the viewer's zone.
                "created_at_dt": artifact.created_at,
                "size_kb": round(artifact.size_bytes / 1024, 1),
                "view_url": request.url_for(
                    "artifacts.show", artifact_id=artifact.id
                ).path,
                "viewer_url": request.url_for(
                    "artifacts.trace_viewer", artifact_id=artifact.id
                ).path,
            }
            for artifact in await CheckResultCoreService.get_artifacts_for_result(
                db, check_id, run.id, run.timestamp
            )
        ]

    @staticmethod
    def _run_options(
        runs: list[CheckRun], *, newest: RecentCheckResult, shown: RecentCheckResult
    ) -> list[dict[str, Any]]:
        """The run selector's options, newest first. The check's newest run is blank,
        so a panel that shows it goes on to the next one when it is drawn again; the
        agent is named when they ran on more than one."""
        agents = {run.agent_name for run in runs}
        return [
            {
                "value": (
                    ""
                    if (run.id, run.timestamp) == (newest.id, newest.timestamp)
                    else str(run.id)
                ),
                "chosen": (run.id, run.timestamp) == (shown.id, shown.timestamp),
                "timestamp": run.timestamp,
                "success": run.success,
                # One an earlier release stored may be no finite figure.
                "latency_ms": (
                    run.latency_ms
                    if run.latency_ms is not None and math.isfinite(run.latency_ms)
                    else None
                ),
                "agent": run.agent_name if len(agents) > 1 else None,
            }
            for run in runs
        ]

    @staticmethod
    def parse_time_range_to_hours(time_range: str) -> int:
        """Convert a time-range string ("4h"/"24h"/"3d"/"7d") to hours (default 4)."""
        if time_range.endswith("h"):
            return int(time_range[:-1])
        if time_range.endswith("d"):
            return int(time_range[:-1]) * 24
        return 4

    @staticmethod
    async def get_check_detail(
        db: AsyncSession,
        request: Request,
        check_id: UUID,
        role: UserRole,
        hours: int = 4,
        result_id: UUID | None = None,
    ) -> dict[str, Any] | None:
        """
        Get full check details including recent history.

        Args:
            db: Database session
            check_id: Check ID
            role: The reader's role: a viewer reads each result masked
            hours: Number of hours of history to fetch (default: 4)
            result_id: The run of a synthetic check to show; its newest by default

        Returns:
            Dictionary with check details

        Raises:
            NotFoundException: The check has no such run
        """
        masked = role == UserRole.VIEWER

        # Get check with agent
        row = await CheckResultCoreService.get_check_with_agent(db, check_id)

        if not row:
            return None

        check, agent = row

        nameserver = (
            await CheckCoreService.get_nameserver(db, check_id) if masked else None
        )

        def shown_error(
            error: str | None, metrics: object, error_kind: str | None
        ) -> str | None:
            """`error` as the reader is shown it; `metrics` and `error_kind`
            are its result's."""
            if not masked:
                return error
            return masked_error(
                error,
                metrics,
                ran_synthetic=check.ran_synthetic,
                configured=(check.target, nameserver),
                error_kind=error_kind,
            )

        # Get recent results based on time range (bucketed by core service)
        raw_rows = await CheckResultCoreService.get_bucketed_history(
            db, check_id, hours
        )

        history_models = [
            ResultProxy(
                row.bucket_time,
                row.success,
                row.latency_ms,
                bucket_error(
                    row.errors,
                    row.metrics,
                    size_noted=row.size_noted,
                    nameservers=row.nameservers,
                    error_kinds=row.error_kinds,
                    masked=masked,
                    ran_synthetic=check.ran_synthetic,
                    configured=(check.target, nameserver),
                ),
                row.metrics,
                check_id,
            )
            for row in raw_rows
        ]

        # The operator configures these; the panel must agree with the values
        # stored at ingest, so both read the same settings.
        alert_defaults = await SettingsCoreService.get_alert_defaults(db)
        ssl_warning_days = alert_defaults.ssl_cert_warning_days
        ssl_critical_days = alert_defaults.ssl_cert_critical_days

        # Convert history to dicts and process SSL certs
        history: list[dict[str, Any]] = []
        for result in history_models:
            metrics = result.get_metrics()  # SSL cert already computed by the server
            error = result.error  # each of the bucket's errors already shown
            if masked:
                metrics = masked_metrics(metrics)
            history_item: dict[str, Any] = {
                "timestamp": result.timestamp.isoformat(),  # ISO string for JSON serialization
                "success": result.success,
                "latency_ms": result.latency_ms,
                "error": error,
                "additional_data": metrics,
            }

            # Complete each section a card is drawn for: the card reads every
            # one of its keys, and a result reports only those of its path (a
            # failed DNS query no flags, a script no page timings). A section
            # that is no mapping is read as one that reported nothing.
            for name, defaults in PANEL_SECTION_DEFAULTS.items():
                section = metrics.get(name) if metrics else None
                if section is not None and not isinstance(section, dict):
                    section = metrics[name] = {}
                if isinstance(section, dict):
                    if name == "synthetic":
                        _complete_synthetic(section)
                    else:
                        _complete_section(section, defaults)

            # Complete the certificate the agent reported: the panel reads the
            # expiry flags unconditionally, so they are set for every cert.
            if metrics:
                _complete_certificate(
                    metrics,
                    warning_days=ssl_warning_days,
                    critical_days=ssl_critical_days,
                )

            history.append(history_item)

        # Prepare chart data (all calculations done server-side)
        chart_data: dict[str, Any] = {
            "width": 800,
            "height": 200,
            "points": [],
            "path_length": 0.0,
            "curve_path": "",
            "labels": {
                "y_axis": {
                    "max": {"value": 0, "text": "0ms", "y": 15},
                    "middle": {"value": 0, "text": "0ms", "y": 105},
                    "min": {"value": 0, "text": "0ms", "y": 195},
                },
                "x_axis": {
                    "start": {"time": "", "text": "", "x": 10},
                    "middle": {"time": "", "text": "", "x": 400},
                    "end": {"time": "", "text": "", "x": 790},
                },
            },
            "has_data": False,
        }

        # Only calculate chart data if we have history with latency values
        # Data is already ordered ASC (oldest first) from database query
        if history:
            # Extract latency values
            latencies = [
                h["latency_ms"] for h in history if h["latency_ms"] is not None
            ]

            if latencies:
                chart_data["has_data"] = True

                # Calculate data bounds
                max_latency = max(latencies)
                min_latency = min(latencies)
                range_latency = (
                    max_latency - min_latency
                    if max_latency > min_latency
                    else max_latency
                )
                range_latency = range_latency if range_latency > 0 else 1

                # Build chart points with coordinates
                points = []
                num_points = len(history)
                for i, h in enumerate(history):
                    if h["latency_ms"] is not None:
                        x = i * (800 / (num_points - 1)) if num_points > 1 else 400
                        y = 180 - (
                            (h["latency_ms"] - min_latency) / range_latency * 160
                        )
                        points.append(
                            {
                                "x": x,
                                "y": y,
                                "success": h["success"],
                                "latency": h["latency_ms"],
                                "timestamp": h["timestamp"],
                            }
                        )

                chart_data["points"] = points

                # Build smooth Bezier curve path
                curve_points = []
                for i, point in enumerate(points):
                    if i == 0:
                        curve_points.append(f"M {point['x']},{point['y']}")
                    else:
                        prev_point = points[i - 1]
                        cp1_x = prev_point["x"] + (point["x"] - prev_point["x"]) * 0.5
                        cp1_y = prev_point["y"]
                        cp2_x = prev_point["x"] + (point["x"] - prev_point["x"]) * 0.5
                        cp2_y = point["y"]
                        curve_points.append(
                            f"C {cp1_x},{cp1_y} {cp2_x},{cp2_y} {point['x']},{point['y']}"
                        )

                chart_data["curve_path"] = " ".join(curve_points)

                # Calculate EXACT Bezier curve path length
                # We need to account for the curve, not just straight lines between points
                path_length = 0.0
                for i in range(1, len(points)):
                    prev_point = points[i - 1]
                    curr_point = points[i]

                    # Control points for this Bezier segment
                    cp1_x = prev_point["x"] + (curr_point["x"] - prev_point["x"]) * 0.5
                    cp1_y = prev_point["y"]
                    cp2_x = prev_point["x"] + (curr_point["x"] - prev_point["x"]) * 0.5
                    cp2_y = curr_point["y"]

                    # Approximate Bezier curve length using control polygon method
                    # Length is approximately the average of the chord and control polygon lengths
                    # Chord length (straight line from prev to curr)
                    dx_chord = curr_point["x"] - prev_point["x"]
                    dy_chord = curr_point["y"] - prev_point["y"]
                    chord_length = (dx_chord * dx_chord + dy_chord * dy_chord) ** 0.5

                    # Control polygon length (prev -> cp1 -> cp2 -> curr)
                    dx1 = cp1_x - prev_point["x"]
                    dy1 = cp1_y - prev_point["y"]
                    leg1 = (dx1 * dx1 + dy1 * dy1) ** 0.5

                    dx2 = cp2_x - cp1_x
                    dy2 = cp2_y - cp1_y
                    leg2 = (dx2 * dx2 + dy2 * dy2) ** 0.5

                    dx3 = curr_point["x"] - cp2_x
                    dy3 = curr_point["y"] - cp2_y
                    leg3 = (dx3 * dx3 + dy3 * dy3) ** 0.5

                    polygon_length = leg1 + leg2 + leg3

                    # Approximate curve length as average of chord and polygon
                    segment_length = (chord_length + polygon_length) / 2.0
                    path_length += segment_length

                # Add 10% safety margin to ensure animation completes fully
                chart_data["path_length"] = path_length * 1.1

                # Y-axis labels
                chart_data["labels"]["y_axis"]["max"] = {
                    "value": max_latency,
                    "text": f"{int(max_latency)}ms",
                    "y": 15,
                }
                chart_data["labels"]["y_axis"]["middle"] = {
                    "value": (max_latency + min_latency) / 2,
                    "text": f"{int((max_latency + min_latency) / 2)}ms",
                    "y": 105,
                }
                chart_data["labels"]["y_axis"]["min"] = {
                    "value": min_latency,
                    "text": f"{int(min_latency)}ms",
                    "y": 195,
                }

                # X-axis labels (ISO timestamps - template will format using user settings)
                if len(history) > 0:
                    chart_data["labels"]["x_axis"]["start"] = {
                        "time": history[0]["timestamp"],
                        "x": 10,
                    }
                    chart_data["labels"]["x_axis"]["middle"] = {
                        "time": history[len(history) // 2]["timestamp"],
                        "x": 400,
                    }
                    chart_data["labels"]["x_axis"]["end"] = {
                        "time": history[-1]["timestamp"],
                        "x": 790,
                    }

        # Create 30-minute status bar (30 bars, one per minute)
        # Always fetch raw data for last 30 minutes regardless of time range
        # TODO: Investigate why bars are not showing gray for minutes without data
        #       - Template syntax changed to use `is none` and `bar['success']`
        #       - Python logic creates `{"success": None, ...}` for empty minutes
        #       - Need to verify actual rendered HTML/CSS classes and Jinja2 template caching
        #       - See CHANGELOG.md Known Issues section for full investigation status
        now = utc_now()
        minute_bars = []

        # Get last 30 minutes of raw data for status bar
        status_bar_results = (
            await CheckResultCoreService.get_raw_results_for_status_bar(db, check_id)
        )

        # Convert status bar results to dicts for Recent Events table (same format as history)
        # Show all results from last 30 minutes (not just first 20) to match status bar
        recent_results = [
            {
                "timestamp": result.timestamp.isoformat(),  # ISO string for template
                "success": result.success,
                "degraded": result.success
                and over_limit(result.latency_ms, check.latency_warn_ms),
                "latency_ms": result.latency_ms,
                "error": shown_error(result.error, result.metrics, result.error_kind),
            }
            for result in status_bar_results
        ]

        # Group results by minute
        minute_buckets: defaultdict[int, list[RecentCheckResult]] = defaultdict(list)
        for recent in status_bar_results:
            # One stamped ahead of now is in the current minute.
            minutes_ago = max(0, int((now - recent.timestamp).total_seconds() / 60))
            if minutes_ago < 30:
                minute_buckets[minutes_ago].append(recent)

        # Create 30 bars (most recent first)
        for minute_offset in range(30):
            results_in_minute = minute_buckets.get(minute_offset, [])
            if results_in_minute:
                # If any check failed in this minute, mark as down
                all_success = all(r.success for r in results_in_minute)
                avg_latency = sum(r.latency_ms or 0 for r in results_in_minute) / len(
                    results_in_minute
                )
                bar: dict[str, bool | int | float | None] = {
                    "success": all_success,
                    "degraded": minute_degraded(
                        ((r.success, r.latency_ms) for r in results_in_minute),
                        check.latency_warn_ms,
                    ),
                    "count": len(results_in_minute),
                    "avg_latency": round(avg_latency, 1),
                    "minutes_ago": minute_offset,
                }
                minute_bars.append(bar)
                logger.info(
                    "Minute bar built",
                    extra={
                        "minute_offset": minute_offset,
                        "all_success": all_success,
                        "success_type": type(all_success).__name__,
                        "result_count": len(results_in_minute),
                    },
                )
            else:
                # No data for this minute - show as unknown
                bar = {
                    "success": None,
                    "degraded": False,
                    "count": 0,
                    "avg_latency": 0,
                    "minutes_ago": minute_offset,
                }
                minute_bars.append(bar)
                logger.info(
                    "Minute bar with no data",
                    extra={
                        "minute_offset": minute_offset,
                        "success": None,
                        "result_count": 0,
                    },
                )

        logger.info(
            "Total bars created",
            extra={"bar_count": len(minute_bars)},
        )
        none_bars = [b for b in minute_bars if b["success"] is None]
        true_bars = [b for b in minute_bars if b["success"] is True]
        false_bars = [b for b in minute_bars if b["success"] is False]
        logger.info(
            "Bar breakdown",
            extra={
                "none_count": len(none_bars),
                "true_count": len(true_bars),
                "false_count": len(false_bars),
            },
        )

        current = await CheckResultCoreService.get_current_results_batch(db, [check_id])

        # Get statistics
        stats = await CheckResultCoreService.get_check_detail_stats(db, check_id, hours)

        # None with no results in the range: no data, not 0 % uptime.
        uptime_pct = (
            shown_percent(stats.successful / stats.total * 100, 2)
            if stats.total
            else None
        )

        # A synthetic check's panel shows one run whole, the newest unless another of
        # its own is chosen. A run of another check is refused, whatever its type.
        chosen_run = await CheckDetailViewService._chosen_run(db, check_id, result_id)
        run = None
        runs: list[dict[str, Any]] = []
        if check.check_type == CheckType.SYNTHETIC:
            newest_run = await CheckResultCoreService.get_latest_result_for_check(
                db, check_id
            )
            if newest_run is not None:
                row_shown = chosen_run or newest_run
                metrics = ResultProxy(
                    row_shown.timestamp, None, None, None, row_shown.metrics
                ).get_metrics()
                section = (masked_metrics(metrics) if masked else metrics).get(
                    "synthetic"
                )
                if section is not None and not isinstance(section, dict):
                    section = {}
                if section is not None:
                    _complete_synthetic(section)
                artifacts = (
                    []
                    if masked
                    else await CheckDetailViewService._run_artifacts(
                        db, request, check_id, row_shown
                    )
                )
                run = {
                    "id": str(row_shown.id),
                    "timestamp": row_shown.timestamp,
                    "success": row_shown.success,
                    "latency_ms": row_shown.latency_ms,
                    "error": shown_error(
                        row_shown.error, row_shown.metrics, row_shown.error_kind
                    ),
                    "synthetic": section,
                    # Not for a viewer: a screenshot or trace records the pages a
                    # check drove, login forms included, and its bytes cannot be
                    # masked, so the artifact routes are an editor's.
                    "artifacts": artifacts,
                    "no_artifacts": (
                        None
                        if masked or artifacts
                        else _NO_RECORDINGS_OF_A_PASS
                        if row_shown.success
                        else _NO_RECORDINGS_OF_A_FAILURE
                    ),
                }
                runs = CheckDetailViewService._run_options(
                    await CheckResultCoreService.list_recent_runs(
                        db,
                        check_id,
                        utc_now() - timedelta(hours=hours),
                        {newest_run.id, row_shown.id},
                    ),
                    newest=newest_run,
                    shown=row_shown,
                )

        dependency_info = await CheckDependencyCoreService.get_dependency_info(
            db, check_id
        )

        # The answers a check was set to keep are an editor's: a masked one can still
        # hold personal data. What a heartbeat's job sent is in the same column, and
        # has a place of its own.
        kept_answer = (
            await CheckResultCoreService.get_latest_kept_answer(
                db, check_id, utc_now() - timedelta(hours=hours)
            )
            if reads_full_target(role) and check.check_type != CheckType.HEARTBEAT
            else None
        )

        # History runs oldest first: the cards show its newest bucket.
        latest = history[-1] if history else None
        check_urls = build_check_urls(request, check_id, hours)
        heartbeat = None
        if check.check_type == CheckType.HEARTBEAT:
            beat = await AdminHeartbeatCoreService.get_heartbeat(db, role, check_id)
            check_urls["edit_form"] = request.url_for(
                "heartbeats.edit", heartbeat_id=check_id
            ).path
            heartbeat = {
                "expected": (
                    f"every {span_text(beat.period_seconds)}, up to "
                    f"{span_text(beat.grace_seconds)} late"
                ),
                "last_call_at": beat.last_call_at,
                "due_at": beat.due_at,
                "last_output": beat.last_output,
                "calls": (
                    address_calls(beat.ping_path, "heartbeat-now")
                    if beat.ping_path
                    else []
                ),
                "replace_url": request.url_for(
                    "heartbeats.replace_address", heartbeat_id=check_id
                ).path,
            }

        return {
            **build_synthetic_view((run or {}).get("synthetic")),
            "run": run,
            "runs": runs,
            "check_urls": check_urls,
            "maintenance": (
                await MaintenanceWindowCoreService.of_checks(db, [check_id])
            ).get(check_id),
            "heartbeat": heartbeat,
            "check": check,
            "slow_ms": current[check_id].slow_ms if check_id in current else None,
            "agent": agent,
            "history": history,
            "latest": latest,
            "recent_results": recent_results,  # Last 30min raw data for Recent Events
            # Built newest first; the panel draws them oldest first, left to right.
            "minute_bars": minute_bars[::-1],
            "hours": hours,
            "chart_data": chart_data,
            # What it depends on, nearest first: each is a DIFFERENT check, so it
            # needs its own href.
            "ancestors": [
                {
                    "name": above.display_name,
                    "url": f"{request.url_for('checks.show', check_id=above.id).path}"
                    f"?hours={hours}",
                    "success": up,
                }
                for above, up in dependency_info.ancestors
            ],
            "dependent_count": dependency_info.dependent_count,
            "descendant_count": dependency_info.descendant_count,
            "on_delete": dependency_info.on_delete,
            "stats": {
                "total_checks": stats.total or 0,
                "successful": stats.successful or 0,
                "failed": (stats.total or 0) - (stats.successful or 0),
                "uptime_pct": uptime_pct,
                "avg_latency_ms": (
                    round(stats.avg_latency, 2) if stats.avg_latency else None
                ),
                "min_latency_ms": (
                    round(stats.min_latency, 2) if stats.min_latency else None
                ),
                "max_latency_ms": (
                    round(stats.max_latency, 2) if stats.max_latency else None
                ),
            },
            "kept_answer": kept_answer,
        }

    @staticmethod
    async def resolve_default_chart_hours(db: AsyncSession) -> int:
        """Hours of history the detail chart shows when the caller didn't pick a range.

        Reads the configured default ("4h"/"24h"/"3d"/…) and converts it to hours —
        both halves of that are presentation decisions, so they live here rather than
        being reassembled by each router that needs a default.
        """
        time_range = await SettingsCoreService.get_setting(
            db, "general.default_chart_time_range", "4h"
        )
        return CheckDetailViewService.parse_time_range_to_hours(time_range)
