"""Scheduler schemas."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Self
from uuid import UUID

from app.models.enum_model import (
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.scheduler_model import JobConfiguration
from app.schemas.base_schema import BaseSchema


@dataclass(frozen=True)
class SchedulerJobUrls:
    """Finished hrefs for one scheduler job row (fw.url_assembly_in_view)."""

    history: str
    run: str
    reset: str
    toggle: str


class _SchedulerJobRow(BaseSchema):
    """What a job's own row holds."""

    id: UUID
    job_key: str
    function_name: str
    display_name: str
    description: str | None
    category: SchedulerJobCategory
    enabled: bool
    parameters: dict[str, Any] | None
    trigger_type: SchedulerTriggerType
    interval_seconds: int | None
    cron_expression: str | None
    timezone: str
    next_run_at: datetime | None
    max_runtime_seconds: int
    lease_token: UUID | None
    lease_expires_at: datetime | None
    retry_limit: int
    retry_count: int
    last_run_at: datetime | None
    last_status: SchedulerExecutionStatus | None
    total_runs: int
    failed_runs: int


class SchedulerJobResponse(_SchedulerJobRow):
    """A scheduled job's configuration and run statistics, as the admin UI shows it."""

    average_duration: float | None

    @classmethod
    def of(cls, job: JobConfiguration, average_duration: float | None) -> Self:
        """The job, with the mean of its runs, which its history gives."""
        row = _SchedulerJobRow.model_validate(job)
        return cls(**dict(row), average_duration=average_duration)


class SchedulerExecutionResponse(BaseSchema):
    """One run of a scheduled job."""

    id: UUID
    job_key: str
    started_at: datetime
    completed_at: datetime | None
    status: SchedulerExecutionStatus
    error_message: str | None
    output: dict[str, Any] | None
    records_processed: int | None
    duration_seconds: float | None


class SchedulerRunResult(BaseSchema):
    """The outcome of running a scheduled job on demand."""

    status: SchedulerExecutionStatus
    execution_id: UUID
    duration_seconds: float | None
    error: str | None = None
    output: dict[str, Any] | None = None  # what the job answered, as its history has it
    job: SchedulerJobResponse  # the job, with this run counted

    @property
    def toast(self) -> tuple[str, str]:
        """The (message, kind) the Run button reports."""
        took = f"{self.duration_seconds or 0:.1f}s"
        if self.status == SchedulerExecutionStatus.FAILED:
            return f"Job failed ({took}) - {self.error}", "error"
        output = self.output or {}
        skipped = output.get("skipped")
        why = f" - {skipped}" if skipped else ""
        if self.status != SchedulerExecutionStatus.SUCCESS:
            return f"Job completed with errors ({took}){why}", "warning"
        if not skipped:
            return f"Job completed ({took})", "success"
        return f"Job held back ({took}){why}", "warning"
