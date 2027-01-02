"""
Scan coverage core service - what a completed network scan found that no check watches.

A host and a port count as watched when an enabled check that runs on the scan's own
agent connects to them. A check of another agent does not count: 10.0.0.5 at one site is
not 10.0.0.5 at the next. It is named beside the gap (`near`), as are a disabled check
and one whose target is a name that may be the host's.
"""

import asyncio
import ipaddress
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import InitVar, dataclass
from datetime import datetime
from itertools import chain, islice
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_reach import HostNames, LikeNames, one_host, reach_of
from app.core.exceptions import JobNotFoundException, ValidationException
from app.core.job_result import read_result
from app.core.scan_check_names import port_category
from app.core.telemetry import spanned
from app.crud.check_crud import CheckCRUD
from app.models.check_model import Check
from app.models.enum_model import CheckType, JobStatus, JobType, UserRole
from app.schemas.job_schema import JobResponse
from app.schemas.scan_coverage_schema import (
    NEAR_LISTED,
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
    "host behind a proxy) does not count as watching it. A reverse name is the word of "
    "whoever holds the address: one the scan gave to several addresses, or to a public "
    "one, is not used."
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


type _Near = dict[int | None, list[NearCheck]]


@dataclass(eq=False, repr=False)
class _Watched:
    """The checks by where they connect, looked up by host and by port: no host of a
    scan is compared with every check."""

    watchers: InitVar[Iterable[tuple[str, _Watcher]]]

    def __post_init__(self, watchers: Iterable[tuple[str, _Watcher]]) -> None:
        self._at: dict[str, list[_Watcher]] = defaultdict(list)
        # By host and port, and by host alone under None.
        self._not_counted: dict[tuple[str, int | None], list[NearCheck]] = defaultdict(
            list
        )
        for host, watcher in watchers:
            self._at[host].append(watcher)
            if watcher.why:
                for port in {None, watcher.port}:
                    self._not_counted[host, port].append(watcher.near())
        self._counted = {
            host: (
                frozenset(w.port for w in at if w.why is None),
                any(w.is_ping for w in at if w.why is None),
            )
            for host, at in self._at.items()
            if any(w.why is None for w in at)
        }
        self._like = LikeNames(self._at)
        self._maybe: dict[tuple[str, bool], _Near] = {}

    def counted(self, hosts: Iterable[str]) -> tuple[set[int | None], bool] | None:
        """The ports the checks that count connect to on `hosts`, and whether one is a
        ping; None when none reaches any."""
        found = [self._counted[host] for host in hosts if host in self._counted]
        if not found:
            return None
        return set[int | None]().union(*(ports for ports, _ in found)), any(
            p for _, p in found
        )

    def near(
        self, hosts: Sequence[str], name: str | None, own: bool, port: int | None
    ) -> list[NearCheck]:
        """The first that may be on `port` of a machine, or on it for None: those on its
        `hosts` that do not count, then those on a name like `name`, and on that very
        name when it is not the machine's `own`."""
        maybe = self._named_like(name, own).get(port, []) if name else []
        reaching = (self._not_counted.get((host, port), []) for host in hosts)
        return list(islice(chain(*reaching, maybe), NEAR_LISTED))

    def _named_like(self, name: str, own: bool) -> _Near:
        """By port, and under None, the first checks on a name like `name`. Kept: many
        hosts of a scan can share a name."""
        known = self._maybe.get((name, own))
        if known is None:
            known = self._maybe[name, own] = defaultdict(list)
            for host in [*([] if own else [name]), *self._like.of(name)]:
                for watcher in self._at.get(host, ()):
                    for port in {None, watcher.port}:
                        if len(known[port]) < NEAR_LISTED:
                            known[port].append(watcher.near("name"))
        return known


@dataclass(frozen=True, slots=True)
class _Judged:
    """A host the scan found, against the checks."""

    host: Mapping[str, Any]
    # What a check may name it by.
    known_by: tuple[str, ...]
    name: str | None
    watched: bool
    has_ping: bool
    watched_ports: list[int]
    unwatched_ports: list[int]

    def order(self) -> tuple[bool, int, int, str]:
        """Hosts no check reaches first, then by address."""
        if self.host["ip"] is None:
            return self.watched, 9, 0, self.host["hostname"] or ""
        address = ipaddress.ip_address(self.host["ip"])
        return self.watched, address.version, int(address), ""

    def gap(self, checks: _Watched) -> HostGap:
        own = self.name in self.known_by
        return HostGap(
            ip=self.host["ip"],
            hostname=self.host["hostname"],
            watched=self.watched,
            has_ping_check=self.has_ping,
            watched_ports=self.watched_ports,
            unwatched_ports=[
                UnwatchedPort(
                    port=port,
                    category=_CATEGORIES.get(port_category(port), "other"),
                    near=checks.near(self.known_by, self.name, own, port),
                )
                for port in self.unwatched_ports
            ],
            near=(
                [] if self.watched else checks.near(self.known_by, self.name, own, None)
            ),
        )


def _judge(host: Mapping[str, Any], names: HostNames, checks: _Watched) -> _Judged:
    address, name = one_host(host["ip"]), one_host(host["hostname"])
    # The name alone is all there is to know a host with no address by.
    own = name is not None and (address is None or names.trusted(name))
    known_by = tuple(each for each in (address, name if own else None) if each)
    counted = checks.counted(known_by)
    ports, has_ping = counted or (set[int | None](), False)
    found = sorted(set(host["open_ports"]))
    return _Judged(
        host,
        known_by,
        name,
        counted is not None,
        has_ping,
        [port for port in found if port in ports],
        [port for port in found if port not in ports],
    )


def _watcher(check: Check, here: Collection[UUID]) -> tuple[str, _Watcher] | None:
    """`check` by the host it connects to; None when its settings name none. It counts
    when it is one of `here`."""
    reach = reach_of(check)
    if reach is None:
        return None
    why: Literal["disabled", "other_agent"] | None = None
    if not check.enabled:
        why = "disabled"
    elif check.id not in here:
        why = "other_agent"
    return reach.host, _Watcher(
        check.id,
        check.display_name,
        check.agent_id,
        check.check_type == CheckType.PING,
        reach.port,
        why,
    )


class ScanOf(NamedTuple):
    """Which scan an answer is about."""

    job_id: UUID
    agent_id: UUID | None
    completed_at: datetime | None


def _answer(
    stored: JobResponse,
    role: UserRole,
    checks: Sequence[Check],
    here: Collection[UUID],
    limit: int,
) -> ScanCoverage:
    """The answer, from what was read: a scan of 65,536 hosts takes seconds, so it is
    worked out in a thread, and reads nothing more."""
    job = JobCoreService.read_by(stored, role)
    return ScanCoverageCoreService.covered(
        ScanOf(job.id, job.agent_id, job.completed_at),
        read_result(JobType.NETWORK_SCAN, job.result or {}),
        checks,
        here,
        limit,
    )


class ScanCoverageCoreService:
    """Hold a scan's result against the checks there are."""

    @staticmethod
    def covered(
        scan: ScanOf,
        result: dict[str, Any],
        checks: Sequence[Check],
        here: Collection[UUID],
        limit: int,
    ) -> ScanCoverage:
        """What `result`, a scan's as its reader may see it, holds that none of `checks`
        watches; those in `here` count."""
        hosts = NetworkScanCoreService.scan_hosts(result)
        watched = _Watched(filter(None, (_watcher(check, here) for check in checks)))
        names = HostNames(hosts)
        judged = [
            _judge(host, names, watched)
            for host in hosts
            if host["ip"] or host["hostname"]
        ]
        gaps = sorted(
            (each for each in judged if not each.watched or each.unwatched_ports),
            key=_Judged.order,
        )
        return ScanCoverage(
            job_id=scan.job_id,
            agent_id=scan.agent_id,
            completed_at=scan.completed_at,
            hosts_found=len(judged),
            hosts_unwatched=sum(not each.watched for each in judged),
            ports_found=sum(
                len(each.watched_ports) + len(each.unwatched_ports) for each in judged
            ),
            ports_unwatched=sum(len(each.unwatched_ports) for each in judged),
            hosts=[each.gap(watched) for each in gaps[:limit]],
            hosts_not_listed=max(0, len(gaps) - limit),
            **NetworkScanCoreService.not_tried_counts(result, hosts),
            compared=_COMPARED,
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def coverage(
        db: AsyncSession, role: UserRole, job_id: UUID, *, limit: int
    ) -> ScanCoverage:
        """What the scan `job_id` found, `limit` hosts of those with a gap listed.

        Raises:
            JobNotFoundException: There is no such job
            ValidationException: It is no completed network scan
        """
        job = await JobApiCoreService.get_job(db, job_id)
        if job is None:
            raise JobNotFoundException(job_id)
        if (
            job.job_type != JobType.NETWORK_SCAN
            or job.status != JobStatus.COMPLETED
            or not job.result
        ):
            raise ValidationException(
                "Only a completed network scan says what is on the network"
            )
        # The checks that count are those the scan's agent runs, or may be handed (a
        # distribute check's pool).
        here: set[UUID] = set()
        if job.agent_id:
            agent = await AgentCoreService.get_agent_by_id(db, job.agent_id)
            here = {
                check.id
                for check in await AgentAssignmentCoreService.get_reportable_checks(
                    db, agent
                )
            }
        checks = await CheckCRUD.list_run_by_agents(db)
        return await asyncio.to_thread(_answer, job, role, checks, here, limit)
