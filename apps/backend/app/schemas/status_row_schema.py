"""A check as one row of the status pages' data: what it is, and how it is now."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from app.core.percent import shown_percent
from app.models.enum_model import CheckHealthStatus, CheckType
from app.schemas.check_schema import DashboardCheck, DashboardCheckAgent
from app.schemas.maintenance_window_schema import CheckMaintenance


@dataclass(eq=False, repr=False)
class StatusRow:
    """Represents a single check status row for UI display."""

    check_id: UUID
    # Carried so the dashboard can name the agent without a second
    # round-trip to the ORM for a row this one already describes.
    agent_id: UUID
    check_name: str
    check_type: CheckType
    target: str
    agent_name: str
    success: bool | None
    latency_ms: float | None
    last_check: datetime | None
    # None when the check has no results in the last 24 hours: no data,
    # never 0 % (every result failed) or 100 %.
    uptime_24h: float | None
    enabled: bool
    fully_qualified_name: str
    check_tags: list[str] = field(default_factory=list)
    agent_tags: list[str] = field(default_factory=list)
    minute_bars: list[dict[str, Any]] = field(default_factory=list)
    depends_on_check_id: UUID | None = None
    dependent_count: int = 0
    # The maintenance window that covers the check now.
    maintenance: CheckMaintenance | None = None
    # The latency that degrades a check that is up, and the limit it is over.
    slow_ms: float | None = None
    latency_warn_ms: int | None = None
    # A heartbeat that is up, whose call is due and still within its grace.
    late: bool = False
    # Set by attach_row_urls() when these rows are headed for a template.
    # Rows built purely for status lookup (DashboardRender) never render, so
    # they legitimately have no URL — hence the loud property below rather
    # than a default that would silently emit an empty hx-get.
    _detail_url: str | None = field(default=None, init=False)

    @property
    def detail_url(self) -> str:
        """Finished href for this check's detail panel.

        Raises:
            RuntimeError: If the row was built without a request. A row that a
                template renders must go through attach_row_urls() first.
        """
        if self._detail_url is None:
            raise RuntimeError(
                f"StatusRow({self.check_id}).detail_url is unset — call "
                "StatusViewService.attach_row_urls(request, rows) before rendering."
            )
        return self._detail_url

    @property
    def status_class(self) -> str:
        """Get CSS class for status badge."""
        if self.success is None:
            return "unknown"
        if self.late:
            return "late"
        if self.slow_ms is not None:
            return "degraded"
        return "success" if self.success else "error"

    @property
    def health(self) -> CheckHealthStatus:
        """Up, down, or unknown when there is no current result (none yet, the
        check is disabled, or it has gone silent)."""
        if self.success is None:
            return CheckHealthStatus.UNKNOWN
        return CheckHealthStatus.UP if self.success else CheckHealthStatus.DOWN

    @property
    def status_text(self) -> str:
        """Get human-readable status text."""
        if self.success is None:
            return "No data"
        if self.late:
            return "Late"
        if self.slow_ms is not None:
            return "Degraded"
        return "Up" if self.success else "Down"

    @property
    def latency_display(self) -> str:
        """Format latency for display."""
        return StatusRow._shown_latency(self.latency_ms)

    @property
    def slow_display(self) -> str:
        """The latency that degrades it, for display."""
        return StatusRow._shown_latency(self.slow_ms)

    @staticmethod
    def _shown_latency(latency_ms: float | None) -> str:
        if latency_ms is None:
            return "-"
        if latency_ms < 1:
            return f"{latency_ms:.2f}ms"
        if latency_ms < 1000:
            return f"{int(latency_ms)}ms"
        return f"{latency_ms / 1000:.2f}s"

    @property
    def uptime_display(self) -> str:
        """Format uptime percentage for display; "-" with no results in 24 h."""
        if self.uptime_24h is None:
            return "-"
        return f"{shown_percent(self.uptime_24h, 1):.1f}%"

    def to_dashboard_check(self) -> DashboardCheck:
        """This row as a dashboard/status-page card.

        Lives here rather than in the renderer because every field already
        belongs to this row — the projection is a rename, not a second query.
        The dashboard used to re-fetch the ORM Check and setattr the status
        onto it, which put an ORM model through the view seam and left the
        status missing whenever the re-fetch found a check the status query had
        not returned.
        """
        return DashboardCheck(
            id=self.check_id,
            display_name=self.check_name,
            check_type=self.check_type,
            target=self.target,
            tags=self.check_tags,
            enabled=self.enabled,
            agent=DashboardCheckAgent(
                id=self.agent_id,
                agent_name=self.agent_name,
                tags=self.agent_tags,
            ),
            latest_status=self.health,
            latest_success=self.success,
            latency_ms=self.latency_ms,
            slow_ms=self.slow_ms,
            latency_warn_ms=self.latency_warn_ms,
            late=self.late,
            uptime_24h=self.uptime_24h,
        )
