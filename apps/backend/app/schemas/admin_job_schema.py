"""
Pydantic schemas for agent jobs on the admin API.

A job's params are held to its type's schema by the core service, so the
request takes them as a mapping. A field the API does not take is refused
(422), never silently dropped.
"""

from datetime import datetime
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.models.enum_model import JobStatus, JobType, ScanCheckKind
from app.schemas.base_schema import CheckTagList, StorableJson, TagList
from app.schemas.job_schema import JobResponse
from app.schemas.paginated_response_schema import PaginatedResponse
from app.schemas.scan_template_schema import ScanMadeCheck, ScanTemplate
from app.shared.jobs.network_scan import MAX_SCAN_PORTS


class JobPage(PaginatedResponse[JobResponse]):
    """One page of jobs."""


class JobSummary(BaseModel):
    """A job in a list: what it is, how it went, and its result in figures."""

    id: UUID
    job_type: JobType
    status: JobStatus
    agent_id: UUID | None
    agent_hostname: str | None
    params: dict[str, Any]
    tags: list[str] | None
    priority: int
    created_by: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    duration_seconds: float | None
    error: str | None
    result_summary: dict[str, Any] | None = Field(
        description="A scan's or a discovery's result in figures; null before it ends"
    )
    result: dict[str, Any] | None = Field(
        description="The whole result, only when it was asked for"
    )


class JobSummaryPage(PaginatedResponse[JobSummary]):
    """One page of jobs, each in summary."""


class AdminJobCreate(BaseModel):
    """A new job: its type, the agent that runs it, and its params."""

    model_config = ConfigDict(extra="forbid")

    job_type: JobType
    agent_id: UUID | None = Field(
        None, description="The agent that runs the job; every job type needs one"
    )
    params: StorableJson = Field(
        default_factory=dict[str, Any],
        description="The job type's params, as `GET /jobs/types` describes them",
    )
    priority: int = Field(0, ge=0, le=100, description="Higher runs first")
    tags: TagList | None = None


class JobTypeInfo(BaseModel):
    """A job type: what it does, where it runs, and the params it takes."""

    job_type: JobType
    display_name: str
    description: str
    requires_agent: bool
    timeout_seconds: int = Field(description="The longest the whole job may run")
    params_schema: dict[str, Any] = Field(description="JSON Schema of `params`")


class AdminJobChecks(BaseModel):
    """Checks to create from a network scan's hosts, on one agent: one kind of them, or
    by a template that says which host and port gets which check.

    A setting left out takes the check defaults from Settings.
    """

    model_config = ConfigDict(extra="forbid")

    # Its schema names the kinds alone, as v1 has it: left out, never sent as null.
    kind: ScanCheckKind | SkipJsonSchema[None] = Field(
        None,
        description="`ping`: a ping check per host. `web`: an HTTP check per web port. "
        "`ssh`, `database`: a TCP check per SSH or database port. `tcp`: a TCP check "
        "per open port those three do not cover, or per port in `ports`. `dns`: a DNS "
        "check per host with port 53 open, which asks that host for example.com; `tcp` "
        "then passes that port over",
    )
    agent_id: UUID = Field(description="The agent the new checks run on")
    interval_seconds: int | None = Field(None, gt=0, le=86400)
    timeout_seconds: int | None = Field(None, gt=0, le=300)
    retry_attempts: int | None = Field(None, ge=0, le=10)
    expected_status: int | None = Field(
        None, ge=100, le=599, description="Web checks only"
    )
    verify_ssl: bool | None = Field(None, description="Web checks only")
    ports: list[Annotated[int, Field(ge=1, le=65535)]] | None = Field(
        None,
        min_length=1,
        max_length=MAX_SCAN_PORTS,
        description="Kind `tcp` only: make checks for these ports, on each host the "
        "scan found them open on",
    )
    tags: CheckTagList = Field(default_factory=list[str])
    template: ScanTemplate | None = Field(
        None, description="In place of kind: a check for each host and port by rule"
    )
    dry_run: bool = Field(
        False, description="Say which checks it would make, and make none"
    )

    @model_validator(mode="after")
    def _one_way(self) -> Self:
        if (self.kind is None) == (self.template is None):
            raise ValueError("Name a kind or a template, one of the two")
        if self.template is not None and self.ports is not None:
            raise ValueError("With a template, ports go in its rules")
        return self

    @model_validator(mode="after")
    def _ports_are_tcp(self) -> Self:
        if self.ports is not None and self.kind != ScanCheckKind.TCP:
            raise ValueError(f"ports goes with kind tcp, not {self.kind}")
        return self


class JobChecksCreated(BaseModel):
    """What a create-checks request made: a host whose check exists is skipped, and
    one no check can be made for (its address is blocked, its name too long) is
    refused, the others' checks still made."""

    created: int
    skipped: int
    refused: int = 0
    errors: list[str] = Field(
        default_factory=list[str],
        description="The first refused checks, each named with the reason",
    )
    dry_run: bool = Field(False, description="True when no check was made")
    checks: list[ScanMadeCheck] = Field(
        default_factory=list,
        description="The checks made by a template, or that a dry run would make",
    )
