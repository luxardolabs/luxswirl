"""
Job-to-check materialization service.

Business logic for turning a completed network scan's hosts into monitoring
checks. Encodes the domain rules:
  - only a completed network_scan job's result is read
  - naming conventions (display name format per check type)
  - port classification (which ports map to which check kinds)
  - duplicate detection against existing checks for the agent, under the
    agent's row lock so two requests at once never both make a check
  - a host no check can be made for is counted and named, the others still made
  - at most BULK_MAX checks per request, refused before any is made
  - which scan_params fields are honored

"""

import asyncio
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, NamedTuple
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_target_validator import CheckTargetBlockedError
from app.core.error_summary import validation_summary
from app.core.exceptions import CheckSharesSeriesException
from app.core.scan_check_names import (
    CATEGORY_PREFIX,
    DNS_ASKED,
    DNS_PORT,
    OTHER,
    check_name,
    port_category,
    port_check_names,
    web_url,
)
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.check_crud import CheckCRUD
from app.crud.dry_run_crud import DryRunCRUD
from app.models.enum_model import CheckType, DnsRecordType, JobStatus, JobType
from app.schemas.admin_check_schema import BULK_MAX
from app.schemas.check_schema import BulkCheckCreateSummary, CheckCreate
from app.services.core._check_endpoints import create_endpoints
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_lookup_core_service import CheckLookupCoreService
from app.services.core.job_core_service import JobCoreService
from app.services.core.network_scan_core_service import NetworkScanCoreService
from app.shared.logger import get_logger
from app.shared.tcp_target import join_host_port

logger = get_logger("luxswirl.services.job_to_check")


@dataclass
class BulkCheckParams:
    """Parameters describing how to materialize checks from a job result."""

    interval: int
    timeout: int
    retry_attempts: int
    agent_id: UUID
    tags: list[str]
    expected_status: int | None = None
    verify_ssl: bool = True
    # The open ports TCP checks are made for; None for each port no other kind covers.
    ports: list[int] | None = None


@dataclass
class QuickCheckParams:
    """Parameters for creating a single check from a per-host quick-action button."""

    agent_id: UUID
    check_type: str
    target: str
    display_name: str
    interval: int
    timeout: int
    retry_attempts: int
    tags: list[str]
    expected_status: int | None = None
    verify_ssl: bool = True
    nameserver: str | None = None
    # Other names a check of the same port may have been made under.
    also: frozenset[str] = frozenset()


class HostCheck(NamedTuple):
    """A check a scan host could become, and the other names it may stand under."""

    name: str
    target: str
    also: tuple[str, ...] = ()


# None for a host the scan result gives no usable address for (counted as skipped).
Candidate = HostCheck | None
CheckBuilder = Callable[[str, str], CheckCreate]

# How many refused checks a summary names, and how much of a target it shows.
_ERRORS_NAMED = 10
_TARGET_SHOWN = 80
# The fields a scan host fills in; every other one is the request's own.
_HOST_FIELDS = frozenset({"display_name", "target", "nameserver"})


def _host_refusal(error: ValidationError | CheckTargetBlockedError) -> str | None:
    """Why a scan host's own name or address is refused; None when what is refused is
    a setting the request gives every check."""
    if isinstance(error, CheckTargetBlockedError):
        return str(error)
    fields = {e["loc"][0] if e["loc"] else "" for e in error.errors()}
    return validation_summary(error) if fields <= _HOST_FIELDS else None


def _new_among(
    candidates: list[Candidate], names: Collection[str]
) -> tuple[list[HostCheck], int]:
    """Those of `candidates` that would be made on an agent whose checks have `names`,
    each once whichever of its names it stands under, and how many are skipped."""
    taken = set(names)
    planned: list[HostCheck] = []
    for candidate in candidates:
        if candidate is not None and taken.isdisjoint(
            (candidate.name, *candidate.also)
        ):
            taken.add(candidate.name)
            planned.append(candidate)
    return planned, len(candidates) - len(planned)


class JobToCheckCoreService:
    """Materialize monitoring checks from a completed network scan's hosts."""

    @staticmethod
    @spanned(ids=("job_id",))
    async def _scan_result(
        db: AsyncSession, job_id: UUID
    ) -> tuple[dict[str, Any] | None, str | None]:
        """The job's result, if the job is a completed network scan with one.

        Returns (result, error_message): error_message is set, and result is
        None, for a job that is missing, has no result, is not a network_scan,
        or has not completed.
        """
        job = await JobCoreService.get_job(db, job_id)
        if not job or not job.result:
            return None, "Job not found or has no result"
        if job.job_type != JobType.NETWORK_SCAN or job.status != JobStatus.COMPLETED:
            return None, "Checks are made only from a completed network scan"
        return job.result, None

    @staticmethod
    def _port_candidates(
        result: dict[str, Any],
        category: str,
        target: Callable[[str, int], str],
        *,
        only: list[int] | None = None,
    ) -> list[Candidate]:
        """One candidate per (host, port) the scan found open, named for `category`:
        the ports in it, or with `only` those ports, whatever category they are in."""
        prefix = CATEGORY_PREFIX[category]
        candidates: list[Candidate] = []
        for host in NetworkScanCoreService.scan_hosts(result):
            ports = [
                port
                for port in host["open_ports"]
                if (
                    port in only
                    if only is not None
                    else port_category(port) == category
                )
            ]
            if not ports:
                continue
            target_host = host["hostname"] or host["ip"]
            if not target_host:
                # No usable address: skip the whole host rather than make a
                # garbage "http://None:80" target.
                candidates.append(None)
                continue
            candidates.extend(
                HostCheck(
                    check_name(prefix, target_host, port),
                    target(target_host, port),
                    # Named ports are asked for as TCP, whatever else checks them.
                    ()
                    if only is not None
                    else tuple(port_check_names(target_host, port, host["ip"])),
                )
                for port in ports
            )
        return candidates

    @staticmethod
    def _tcp_builder(params: BulkCheckParams) -> CheckBuilder:
        """A TCP check with `params`' settings, from its name and target."""

        def build(name: str, target: str) -> CheckCreate:
            return CheckCreate(
                display_name=name,
                check_type=CheckType.TCP,
                target=target,
                interval_seconds=params.interval,
                timeout_seconds=params.timeout,
                retry_attempts=params.retry_attempts,
                enabled=True,
                tags=params.tags,
            )

        return build

    @staticmethod
    def _dns_candidates(result: dict[str, Any]) -> list[Candidate]:
        """One candidate per host whose DNS port the scan found open, its target the
        host's address: a DNS check asks an address, never a name."""
        return [
            HostCheck(name, host["ip"], tuple(also)) if host["ip"] else None
            for host in NetworkScanCoreService.scan_hosts(result)
            if DNS_PORT in host["open_ports"]
            for name, *also in [
                port_check_names(
                    host["hostname"] or host["ip"] or "", DNS_PORT, host["ip"]
                )
            ]
        ]

    @staticmethod
    def _dns_builder(params: BulkCheckParams) -> CheckBuilder:
        """A DNS check that asks an address for `DNS_ASKED`, from its name and that."""

        def build(name: str, address: str) -> CheckCreate:
            return CheckCreate(
                display_name=name,
                check_type=CheckType.DNS,
                target=DNS_ASKED,
                nameserver=address,
                record_type=DnsRecordType.A,
                interval_seconds=params.interval,
                timeout_seconds=params.timeout,
                retry_attempts=params.retry_attempts,
                enabled=True,
                tags=params.tags,
            )

        return build

    @staticmethod
    @spanned(ids=("job_id",))
    async def _create_new(
        db: AsyncSession,
        job_id: UUID,
        params: BulkCheckParams,
        candidates: list[Candidate],
        build: CheckBuilder,
        check_kind: str,
    ) -> tuple[BulkCheckCreateSummary | None, str | None]:
        """Create each candidate the agent has no check of yet by its names, and
        that no check placed by selector already runs on the agent under its
        name, type and target (`_check_series_names`).

        Their hosts are looked up before anything is held, for a request's time at
        most. The agent's check names are held (`CheckCoreService.hold_check_names`)
        before they are read, to the transaction's end, so a second request for the same
        agent waits for this one's checks and then skips them. A request that
        would make more than BULK_MAX checks is refused before any is made. A
        check refused for its host's own name or address, before any write, is
        counted and named, and the others are made.
        """
        planned, _ = _new_among(
            candidates, await CheckCRUD.display_names_for_agent(db, params.agent_id)
        )
        # More than a request makes are refused below, and never looked up.
        endpoints = await asyncio.to_thread(
            CheckLookupCoreService.create_endpoints_of,
            planned if len(planned) <= BULK_MAX else (),
            lambda each: build(each.name, each.target),
        )
        vetted = await CheckLookupCoreService.look_up(db, endpoints, in_request=True)
        await CheckCoreService.hold_check_names(db, params.agent_id)
        planned, skipped_count = _new_among(
            candidates, await CheckCRUD.display_names_for_agent(db, params.agent_id)
        )

        if len(planned) > BULK_MAX:
            return None, (
                f"One request makes at most {BULK_MAX:,} checks; "
                f"this scan would make {len(planned):,}"
            )

        made: list[str] = []
        refused_count = 0
        errors: list[str] = []
        for name, target, _ in planned:
            await DryRunCRUD.give_way(db)
            try:
                await CheckCoreService.create_check(
                    db,
                    params.agent_id,
                    build(name, target),
                    skip_config_update=True,
                    vetted=vetted,
                )
            except CheckSharesSeriesException as exc:
                record_exception_in_span(exc)
                # A check placed by selector already runs on the agent under
                # this name, type and target: the host is covered, so it is
                # skipped as a name the agent has is. Refused before any write.
                skipped_count += 1
                continue
            except (ValidationError, CheckTargetBlockedError) as e:
                record_exception_in_span(e)
                refusal = _host_refusal(e)
                if refusal is None:
                    raise
                refused_count += 1
                if len(errors) < _ERRORS_NAMED:
                    errors.append(f"{target[:_TARGET_SHOWN]}: {refusal}")
                continue
            made.append(name)
        if made:
            await CheckCoreService.mark_checks_changed(db, params.agent_id)

        logger.info(
            "Bulk created checks from job",
            extra={
                "check_kind": check_kind,
                "created_count": len(made),
                "skipped_count": skipped_count,
                "refused_count": refused_count,
                "job_id": str(job_id),
            },
        )
        return (
            BulkCheckCreateSummary(
                len(made), skipped_count, refused_count, errors, made
            ),
            None,
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def create_ping_checks_from_job(
        db: AsyncSession, job_id: UUID, params: BulkCheckParams
    ) -> tuple[BulkCheckCreateSummary | None, str | None]:
        """Create one ping check per discovered host."""
        result, error = await JobToCheckCoreService._scan_result(db, job_id)
        if result is None:
            return None, error
        if "discovered_hosts" not in result:
            return None, "Job not found or has no discovered hosts"

        candidates: list[Candidate] = []
        for host in NetworkScanCoreService.scan_hosts(result):
            target = host.get("hostname") or host.get("ip")
            candidates.append(
                HostCheck(check_name("ping", target), target) if target else None
            )

        def build(name: str, target: str) -> CheckCreate:
            return CheckCreate(
                display_name=name,
                check_type=CheckType.PING,
                target=target,
                interval_seconds=params.interval,
                timeout_seconds=params.timeout,
                retry_attempts=params.retry_attempts,
                enabled=True,
                tags=params.tags,
            )

        return await JobToCheckCoreService._create_new(
            db, job_id, params, candidates, build, "ping"
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def create_web_checks_from_job(
        db: AsyncSession, job_id: UUID, params: BulkCheckParams
    ) -> tuple[BulkCheckCreateSummary | None, str | None]:
        """Create one HTTP check per (web-host, web-port) pair from a network scan."""
        result, error = await JobToCheckCoreService._scan_result(db, job_id)
        if result is None:
            return None, error

        def build(name: str, target: str) -> CheckCreate:
            return CheckCreate(
                display_name=name,
                check_type=CheckType.HTTP,
                target=target,
                interval_seconds=params.interval,
                timeout_seconds=params.timeout,
                retry_attempts=params.retry_attempts,
                enabled=True,
                expected_status=params.expected_status,
                verify_ssl=params.verify_ssl,
                tags=params.tags,
            )

        return await JobToCheckCoreService._create_new(
            db,
            job_id,
            params,
            JobToCheckCoreService._port_candidates(result, "web", web_url),
            build,
            "http",
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def create_ssh_checks_from_job(
        db: AsyncSession, job_id: UUID, params: BulkCheckParams
    ) -> tuple[BulkCheckCreateSummary | None, str | None]:
        """Create one TCP check per (ssh-host, ssh-port) pair from a network scan."""
        result, error = await JobToCheckCoreService._scan_result(db, job_id)
        if result is None:
            return None, error
        return await JobToCheckCoreService._create_new(
            db,
            job_id,
            params,
            JobToCheckCoreService._port_candidates(result, "ssh", join_host_port),
            JobToCheckCoreService._tcp_builder(params),
            "ssh",
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def create_database_checks_from_job(
        db: AsyncSession, job_id: UUID, params: BulkCheckParams
    ) -> tuple[BulkCheckCreateSummary | None, str | None]:
        """Create one TCP check per (db-host, db-port) pair from a network scan."""
        result, error = await JobToCheckCoreService._scan_result(db, job_id)
        if result is None:
            return None, error
        return await JobToCheckCoreService._create_new(
            db,
            job_id,
            params,
            JobToCheckCoreService._port_candidates(result, "database", join_host_port),
            JobToCheckCoreService._tcp_builder(params),
            "database",
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def create_tcp_checks_from_job(
        db: AsyncSession, job_id: UUID, params: BulkCheckParams
    ) -> tuple[BulkCheckCreateSummary | None, str | None]:
        """Create one TCP check per (host, open port) pair from a network scan: the
        ports `params.ports` names, or each one no web, SSH or database check covers.
        A DNS server that has its DNS check is skipped."""
        result, error = await JobToCheckCoreService._scan_result(db, job_id)
        if result is None:
            return None, error
        return await JobToCheckCoreService._create_new(
            db,
            job_id,
            params,
            JobToCheckCoreService._port_candidates(
                result,
                OTHER,
                join_host_port,
                only=params.ports,
            ),
            JobToCheckCoreService._tcp_builder(params),
            "tcp",
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def create_dns_checks_from_job(
        db: AsyncSession, job_id: UUID, params: BulkCheckParams
    ) -> tuple[BulkCheckCreateSummary | None, str | None]:
        """Create one DNS check per host whose DNS port the scan found open, which
        asks that host for a name (`DNS_ASKED`)."""
        result, error = await JobToCheckCoreService._scan_result(db, job_id)
        if result is None:
            return None, error
        return await JobToCheckCoreService._create_new(
            db,
            job_id,
            params,
            JobToCheckCoreService._dns_candidates(result),
            JobToCheckCoreService._dns_builder(params),
            "dns",
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def create_other_checks_from_job(
        db: AsyncSession, job_id: UUID, params: BulkCheckParams
    ) -> tuple[BulkCheckCreateSummary | None, str | None]:
        """Create the fitting check of each open port no web, SSH or database check
        covers, in one plan: a DNS check for a DNS server whose address the scan
        gives, a TCP check for the rest."""
        result, error = await JobToCheckCoreService._scan_result(db, job_id)
        if result is None:
            return None, error
        dns = [each for each in JobToCheckCoreService._dns_candidates(result) if each]
        served = {name for each in dns for name in each.also}
        tcp = [
            each
            for each in JobToCheckCoreService._port_candidates(
                result, OTHER, join_host_port
            )
            if each is None or each.name not in served
        ]
        named_dns = {each.name for each in dns}
        build_dns = JobToCheckCoreService._dns_builder(params)
        build_tcp = JobToCheckCoreService._tcp_builder(params)
        return await JobToCheckCoreService._create_new(
            db,
            job_id,
            params,
            [*dns, *tcp],
            lambda name, target: (build_dns if name in named_dns else build_tcp)(
                name, target
            ),
            "other",
        )

    @staticmethod
    @spanned()
    async def create_single_check(
        db: AsyncSession, params: QuickCheckParams
    ) -> tuple[bool, str | None]:
        """
        Create one check from a per-host quick-action button (network scan UI).

        Returns (created, error_message). `created` is False (with error_message
        set) if the check name already exists for the agent or validation fails.
        The agent's check names are held before they are read, as in the
        bulk creators, so two clicks at once make the check once.
        """
        check_data = CheckCreate(
            display_name=params.display_name,
            check_type=CheckType(params.check_type),
            target=params.target,
            interval_seconds=params.interval,
            timeout_seconds=params.timeout,
            retry_attempts=params.retry_attempts,
            enabled=True,
            expected_status=params.expected_status
            if params.check_type == "http"
            else None,
            verify_ssl=params.verify_ssl if params.check_type == "http" else True,
            nameserver=params.nameserver if params.check_type == "dns" else None,
            record_type=DnsRecordType.A if params.check_type == "dns" else None,
            tags=params.tags,
        )
        vetted = await CheckLookupCoreService.look_up(
            db, create_endpoints(check_data), in_request=True
        )
        await CheckCoreService.hold_check_names(db, params.agent_id)
        if not {params.display_name, *params.also}.isdisjoint(
            await CheckCRUD.display_names_for_agent(db, params.agent_id)
        ):
            return False, "Check already exists"
        await CheckCoreService.create_check(
            db, params.agent_id, check_data, vetted=vetted
        )
        logger.info(
            "Quick-created single check",
            extra={
                "check_type": params.check_type,
                "display_name": params.display_name,
                "agent_id": str(params.agent_id),
            },
        )
        return True, None
