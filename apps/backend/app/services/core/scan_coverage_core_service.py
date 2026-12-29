"""
Scan coverage core service - what a completed network scan found that no check watches.

A host and a port count as watched when an enabled check that runs on the scan's own
agent connects to them. A check of another agent does not count: 10.0.0.5 at one site is
not 10.0.0.5 at the next. It is named beside the gap (`near`), as are a disabled check
and one whose target is a name that may be the host's.
"""

import ipaddress
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_reach import HostNames, alike, one_host, reach_of
from app.core.exceptions import JobNotFoundException, ValidationException
from app.core.job_result import read_result
from app.core.scan_check_names import port_category
from app.crud.check_crud import CheckCRUD
from app.models.enum_model import CheckType, JobStatus, JobType, UserRole
from app.schemas.scan_coverage_schema import (
    HostGap,
    NearCheck,
    ScanCategory,
    ScanCoverage,
    UnwatchedPort,
)
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.job_api_core_service import JobApiCoreService
from app.services.core.job_core_service import JobCoreService
from app.services.core.network_scan_core_service import NetworkScanCoreService

_CATEGORIES: dict[str, ScanCategory] = {
    "web": "web",
    "ssh": "ssh",
    "database": "database",
}

_COMPARED = (
    "Each host's address and reverse DNS name against the host of every check that runs "
    "on the scan's agent, as written: connect_to in place of the target where a check has "
    "one, the nameserver of a DNS check, the server of a database check. No name is "
    "looked up, so a check whose target is another name of a host (an alias, a virtual "
    "host behind a proxy) does not count as watching it, and a reverse name the scan "
    "gave to several addresses is not used."
)


@dataclass(frozen=True, slots=True)
class _Watcher:
    """A check by where it connects; `why` it does not count, None when it does."""

    check_id: UUID
    name: str
    agent_id: UUID
    is_ping: bool
    port: int | None
    why: Literal["disabled", "other_agent"] | None

    def near(self, why: Literal["name"] | None = None) -> NearCheck:
        return NearCheck(
            check_id=self.check_id,
            name=self.name,
            agent_id=self.agent_id,
            why=why or self.why or "name",
        )


def _in_order(gap: HostGap) -> tuple[bool, int, int, str]:
    """Hosts no check reaches first, then by address."""
    if gap.ip is None:
        return gap.watched, 9, 0, gap.hostname or ""
    address = ipaddress.ip_address(gap.ip)
    return gap.watched, address.version, int(address), ""


class ScanCoverageCoreService:
    """Hold a scan's result against the checks there are."""

    @staticmethod
    async def _watchers(
        db: AsyncSession, agent_id: UUID | None
    ) -> dict[str, list[_Watcher]]:
        """Every check that connects somewhere it says, by its host. The checks that
        count are those `agent_id` runs, or may be handed (a distribute check's pool)."""
        agent = (
            await AgentCoreService.get_agent_by_id(db, agent_id) if agent_id else None
        )
        here = (
            {
                c.id
                for c in await AgentAssignmentCoreService.get_reportable_checks(
                    db, agent
                )
            }
            if agent
            else set[UUID]()
        )
        by_host: dict[str, list[_Watcher]] = defaultdict(list)
        for check in await CheckCRUD.list_run_by_agents(db):
            reach = reach_of(check)
            if reach is None:
                continue
            why: Literal["disabled", "other_agent"] | None = None
            if not check.enabled:
                why = "disabled"
            elif check.id not in here:
                why = "other_agent"
            by_host[reach.host].append(
                _Watcher(
                    check.id,
                    check.display_name,
                    check.agent_id,
                    check.check_type == CheckType.PING,
                    reach.port,
                    why,
                )
            )
        return by_host

    @staticmethod
    def _gap(
        host: Mapping[str, Any],
        by_host: Mapping[str, list[_Watcher]],
        names: HostNames,
    ) -> HostGap:
        """One host the scan found, with the ports nothing watches."""
        address, name = one_host(host["ip"]), one_host(host["hostname"])
        shared = name is not None and name in names.shared
        own = [
            each for each in (address, name) if each and not (shared and each == name)
        ]
        reaching = [watcher for each in own for watcher in by_host.get(each, ())]
        # Named like the host, and nothing says that they are one.
        maybe = [
            watcher
            for other, watchers in by_host.items()
            if name and (alike(other, [name]) or (shared and other == name))
            for watcher in watchers
        ]
        counted = [watcher for watcher in reaching if watcher.why is None]
        ports = {watcher.port for watcher in counted}

        def near(port: int | None) -> list[NearCheck]:
            """Those that may be on this port, or on the host for None."""
            return [w.near() for w in reaching if w.why and port in (None, w.port)] + [
                w.near("name") for w in maybe if port in (None, w.port)
            ]

        found = sorted(set(host["open_ports"]))
        return HostGap(
            ip=host["ip"],
            hostname=host["hostname"],
            watched=bool(counted),
            has_ping_check=any(watcher.is_ping for watcher in counted),
            watched_ports=[port for port in found if port in ports],
            unwatched_ports=[
                UnwatchedPort(
                    port=port,
                    category=_CATEGORIES.get(port_category(port), "other"),
                    near=near(port),
                )
                for port in found
                if port not in ports
            ],
            near=[] if counted else near(None),
        )

    @staticmethod
    async def coverage(
        db: AsyncSession, role: UserRole, job_id: UUID, *, limit: int
    ) -> ScanCoverage:
        """What the scan `job_id` found, `limit` hosts of those with a gap listed.

        Raises:
            JobNotFoundException: There is no such job
            ValidationException: It is no completed network scan
        """
        stored = await JobApiCoreService.get_job(db, job_id)
        if stored is None:
            raise JobNotFoundException(job_id)
        job = JobCoreService.read_by(stored, role)
        if (
            job.job_type != JobType.NETWORK_SCAN
            or job.status != JobStatus.COMPLETED
            or not job.result
        ):
            raise ValidationException(
                "Only a completed network scan says what is on the network"
            )
        result = read_result(JobType.NETWORK_SCAN, job.result)
        hosts = NetworkScanCoreService.scan_hosts(result)
        by_host = await ScanCoverageCoreService._watchers(db, job.agent_id)
        names = HostNames(hosts)
        judged = [
            ScanCoverageCoreService._gap(host, by_host, names)
            for host in hosts
            if host["ip"] or host["hostname"]
        ]
        gaps = sorted(_with_gaps(judged), key=_in_order)
        return ScanCoverage(
            job_id=job_id,
            agent_id=job.agent_id,
            completed_at=job.completed_at,
            hosts_found=len(judged),
            hosts_unwatched=sum(not gap.watched for gap in judged),
            ports_found=sum(
                len(gap.watched_ports) + len(gap.unwatched_ports) for gap in judged
            ),
            ports_unwatched=sum(len(gap.unwatched_ports) for gap in judged),
            hosts=gaps[:limit],
            hosts_not_listed=max(0, len(gaps) - limit),
            **NetworkScanCoreService.not_tried_counts(result, hosts),
            compared=_COMPARED,
        )


def _with_gaps(judged: Iterable[HostGap]) -> list[HostGap]:
    return [gap for gap in judged if not gap.watched or gap.unwatched_ports]
