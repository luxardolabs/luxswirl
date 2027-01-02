"""
Admin API job core service - agent jobs (network scan and discover), by id.

The job rules live in JobCoreService (params held to the type's schema, an
agent required) and JobToCheckCoreService (which hosts become which checks);
this service shapes them for the API and raises its typed errors.
"""

from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    JobFinishedException,
    JobNotFoundException,
    ValidationException,
)
from app.core.telemetry import spanned
from app.crud.check_crud import CheckCRUD
from app.crud.dry_run_crud import DryRunCRUD
from app.models.enum_model import CheckType, JobStatus, JobType, ScanCheckKind, UserRole
from app.schemas.admin_job_schema import (
    AdminJobChecks,
    AdminJobCreate,
    JobChecksCreated,
    JobPage,
    JobSummary,
    JobSummaryPage,
    JobTypeInfo,
)
from app.schemas.job_schema import JobCreate, JobResponse
from app.schemas.pagination_schema import build_pagination
from app.schemas.scan_template_schema import ScanMadeCheck
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.job_api_core_service import JobApiCoreService
from app.services.core.job_core_service import JOB_CLASSES, JobCoreService
from app.services.core.job_to_check_core_service import (
    BulkCheckParams,
    JobToCheckCoreService,
)
from app.services.core.network_discover_core_service import NetworkDiscoverCoreService
from app.services.core.network_scan_core_service import NetworkScanCoreService
from app.services.core.scan_template_core_service import ScanTemplateCoreService
from app.services.core.settings_core_service import SettingsCoreService

_CREATE_CHECKS = {
    ScanCheckKind.PING: JobToCheckCoreService.create_ping_checks_from_job,
    ScanCheckKind.WEB: JobToCheckCoreService.create_web_checks_from_job,
    ScanCheckKind.SSH: JobToCheckCoreService.create_ssh_checks_from_job,
    ScanCheckKind.DATABASE: JobToCheckCoreService.create_database_checks_from_job,
    ScanCheckKind.DNS: JobToCheckCoreService.create_dns_checks_from_job,
    ScanCheckKind.TCP: JobToCheckCoreService.create_tcp_checks_from_job,
}

# What a job's result comes to in a list, by job type.
_RESULT_COUNTS: dict[JobType, Callable[[dict[str, Any]], dict[str, Any]]] = {
    JobType.NETWORK_SCAN: NetworkScanCoreService.result_counts,
    JobType.NETWORK_DISCOVER: NetworkDiscoverCoreService.result_counts,
}


class AdminJobCoreService:
    """Agent jobs for the admin API."""

    @staticmethod
    @spanned(ids=("agent_id",))
    async def list_jobs(
        db: AsyncSession,
        role: UserRole,
        *,
        page: int,
        per_page: int,
        status: JobStatus | None = None,
        job_type: JobType | None = None,
        agent_id: UUID | None = None,
        tag: str | None = None,
        include_result: bool = True,
    ) -> JobPage:
        """One page of jobs, highest priority first, then newest, each as
        `role` may read it (`JobCoreService.read_by`), its `result` None when
        `include_result` is false."""
        jobs, total = await JobCoreService.list_jobs(
            db,
            agent_id=agent_id,
            status=status,
            job_type=job_type,
            tag=tag,
            offset=(page - 1) * per_page,
            limit=per_page,
        )
        hostnames = await AgentCoreService.get_hostnames_by_ids(
            db, [job.agent_id for job in jobs if job.agent_id]
        )
        read = [
            JobCoreService.read_by(
                JobApiCoreService.to_response(
                    job, hostnames.get(job.agent_id) if job.agent_id else None
                ),
                role,
            )
            for job in jobs
        ]
        if not include_result:
            read = [job.model_copy(update={"result": None}) for job in read]
        return JobPage.of(
            read, build_pagination(page=page, per_page=per_page, total=total)
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def list_job_summaries(
        db: AsyncSession,
        role: UserRole,
        *,
        page: int,
        per_page: int,
        status: JobStatus | None = None,
        job_type: JobType | None = None,
        agent_id: UUID | None = None,
        tag: str | None = None,
        include_result: bool = False,
    ) -> JobSummaryPage:
        """`list_jobs` with each result in figures (`JobSummary`), and the result
        itself, its hosts listed once, only when `include_result` asks for it."""
        jobs = await AdminJobCoreService.list_jobs(
            db,
            role,
            page=page,
            per_page=per_page,
            status=status,
            job_type=job_type,
            agent_id=agent_id,
            tag=tag,
        )
        return JobSummaryPage(
            **jobs.model_dump(exclude={"items"}),
            items=[
                AdminJobCoreService._summary(job, include_result=include_result)
                for job in jobs.items
            ],
        )

    @staticmethod
    def _summary(job: JobResponse, *, include_result: bool) -> JobSummary:
        fields = job.model_dump(include=set(JobSummary.model_fields) - {"result"})
        counts = _RESULT_COUNTS.get(job.job_type)
        return JobSummary(
            **fields,
            result_summary=counts(job.result) if counts and job.result else None,
            result=(
                AdminJobCoreService._one_listing(job).result if include_result else None
            ),
        )

    @staticmethod
    def _one_listing(job: JobResponse) -> JobResponse:
        """`job` with a scan's hosts listed once, each with its categories."""
        if job.job_type != JobType.NETWORK_SCAN or job.result is None:
            return job
        return job.model_copy(
            update={"result": NetworkScanCoreService.one_listing(job.result)}
        )

    @staticmethod
    def job_types() -> list[JobTypeInfo]:
        return [
            JobTypeInfo(
                job_type=job_type,
                display_name=job_class.display_name,
                description=job_class.display_description,
                requires_agent=job_class.requires_agent,
                timeout_seconds=job_class.default_timeout_seconds,
                params_schema=job_class.params_schema.model_json_schema(),
            )
            for job_type, job_class in JOB_CLASSES.items()
        ]

    @staticmethod
    @spanned(ids=("job_id",))
    async def get_job(db: AsyncSession, role: UserRole, job_id: UUID) -> JobResponse:
        """One job, as `role` may read it (`JobCoreService.read_by`). A scan's hosts
        are grouped and named as they would be today, whatever release stored them.

        Raises:
            JobNotFoundException: If there is no such job
        """
        job = await AdminJobCoreService._get_job(db, job_id)
        if job.job_type == JobType.NETWORK_SCAN and job.result:
            job = job.model_copy(
                update={"result": NetworkScanCoreService.enrich_result(job.result)}
            )
        return JobCoreService.read_by(job, role)

    @staticmethod
    @spanned(ids=("job_id",))
    async def get_job_one_listing(
        db: AsyncSession, role: UserRole, job_id: UUID
    ) -> JobResponse:
        """`get_job` with a scan's hosts listed once, for a client that reads the
        result as text.

        Raises:
            JobNotFoundException: If there is no such job
        """
        return AdminJobCoreService._one_listing(
            await AdminJobCoreService.get_job(db, role, job_id)
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def _get_job(db: AsyncSession, job_id: UUID) -> JobResponse:
        """One job as stored, for an editor's change to answer with."""
        job = await JobApiCoreService.get_job(db, job_id)
        if job is None:
            raise JobNotFoundException(job_id)
        return job

    @staticmethod
    @spanned()
    async def create_job(
        db: AsyncSession, username: str, data: AdminJobCreate
    ) -> JobResponse:
        """Queue a job for its agent, recorded as `username`'s."""
        return await JobApiCoreService.create_job(
            db, JobCreate(**data.model_dump()), created_by=username
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def cancel_job(db: AsyncSession, job_id: UUID) -> JobResponse:
        """Cancel an unfinished job.

        Raises:
            JobNotFoundException: If there is no such job
            JobFinishedException: If the job has already finished
        """
        await AdminJobCoreService._get_job(db, job_id)
        if not await JobApiCoreService.cancel_job(db, job_id):
            raise JobFinishedException(job_id)
        return await AdminJobCoreService._get_job(db, job_id)

    @staticmethod
    @spanned(ids=("job_id",))
    async def delete_job(db: AsyncSession, job_id: UUID) -> None:
        await JobCoreService.delete_job(db, job_id)

    @staticmethod
    @spanned(ids=("job_id",))
    async def create_checks(
        db: AsyncSession, job_id: UUID, data: AdminJobChecks
    ) -> JobChecksCreated:
        """Create checks from a scan's hosts, of one kind or by a template. A dry run
        makes them the same way, in a savepoint that is rolled back.

        Raises:
            JobNotFoundException: If there is no such job
            ValidationException: If the job is not a completed network scan
                with a result, or the request would make more checks than one
                may (none is made)
        """
        if data.dry_run:
            async with DryRunCRUD.undone(db):
                made = await AdminJobCoreService._made_and_named(db, job_id, data)
            return made.model_copy(update={"dry_run": True})
        if data.template is not None:
            return await AdminJobCoreService._made_and_named(db, job_id, data)
        made, _ = await AdminJobCoreService._make_checks(db, job_id, data)
        return made

    @staticmethod
    @spanned(ids=("job_id",))
    async def _made_and_named(
        db: AsyncSession, job_id: UUID, data: AdminJobChecks
    ) -> JobChecksCreated:
        """`_make_checks`' answer, with the checks it made as they are stored."""
        made, made_names = await AdminJobCoreService._make_checks(db, job_id, data)
        # By name, one check's on each agent: whatever another request makes meanwhile
        # is under others.
        mine = set(made_names)
        checks = await CheckCRUD.list_for_agent(db, data.agent_id)
        names = {check.id: check.display_name for check in checks}
        return made.model_copy(
            update={
                "checks": [
                    ScanMadeCheck(
                        name=check.display_name,
                        check_type=CheckType(check.check_type),
                        target=check.target,
                        tags=check.tags or [],
                        depends_on=(
                            names.get(check.depends_on_check_id)
                            if check.depends_on_check_id
                            else None
                        ),
                    )
                    for check in checks
                    if check.display_name in mine
                ]
            }
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def _make_checks(
        db: AsyncSession, job_id: UUID, data: AdminJobChecks
    ) -> tuple[JobChecksCreated, list[str]]:
        """What was made, with the names of the checks."""
        job = await AdminJobCoreService._get_job(db, job_id)
        if data.template is not None:
            if (
                job.job_type != JobType.NETWORK_SCAN
                or job.status != JobStatus.COMPLETED
            ):
                raise ValidationException(
                    "Checks are made only from a completed network scan"
                )
            return await ScanTemplateCoreService.create(
                db, job.result, data, data.template
            )
        if data.kind is None:  # the request names one of the two
            raise ValidationException("Name a kind or a template")
        defaults = await SettingsCoreService.get_check_defaults(db)
        params = BulkCheckParams(
            interval=(
                defaults.interval_seconds
                if data.interval_seconds is None
                else data.interval_seconds
            ),
            timeout=(
                defaults.timeout_seconds
                if data.timeout_seconds is None
                else data.timeout_seconds
            ),
            retry_attempts=(
                defaults.retry_attempts
                if data.retry_attempts is None
                else data.retry_attempts
            ),
            agent_id=data.agent_id,
            tags=data.tags,
            ports=data.ports,
            expected_status=(
                defaults.expected_status
                if data.expected_status is None
                else data.expected_status
            ),
            verify_ssl=(
                defaults.verify_ssl if data.verify_ssl is None else data.verify_ssl
            ),
        )
        summary, error = await _CREATE_CHECKS[data.kind](db, job_id, params)
        if summary is None:
            raise ValidationException(error or "The job has no scan result")
        return (
            JobChecksCreated(
                created=summary.created_count,
                skipped=summary.skipped_count,
                refused=summary.refused_count,
                errors=summary.errors,
            ),
            summary.made,
        )
