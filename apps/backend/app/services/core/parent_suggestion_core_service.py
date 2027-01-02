"""
Parent suggestion core service - which checks belong under their machine's ping check.

With a check of a service under the ping of its machine, one dead machine makes one
notification. This reads the checks and says what could be linked, and which dependents
no longer sit on the machine their parent pings. It changes nothing: a suggestion is
applied by the dependents call, which takes the locks and judges synthetic checks and
chains as ever.
"""

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_reach import HostNames, is_address, reach_of
from app.core.dependency_chain import DependencyLinks
from app.core.job_result import read_result
from app.core.synthetic_guard import SYNTHETIC
from app.core.telemetry import spanned
from app.crud.check_crud import CheckCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.job_crud import JobCRUD
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode, CheckType, JobType
from app.schemas.scan_coverage_schema import (
    MAX_LISTED,
    ParentElsewhere,
    ParentSuggestions,
    RefusedLink,
    SuggestedDependent,
    SuggestedParent,
)
from app.services.core.network_scan_core_service import NetworkScanCoreService

_COMPARED = (
    "The host of each check, as written, with the host of the ping checks of the same "
    "agent: connect_to in place of the target where a check has one, the nameserver of a "
    "DNS check, the server of a database check. An address and a name are taken for one "
    "machine only when the agent's last completed network scan found them together, and "
    "never for a public address, whose holder chooses its reverse name. No "
    "name is looked up, so a name that now leads to another machine is not noticed, and "
    "neither is a check that reaches its service through a proxy. Checks placed by a "
    "selector run on several agents and are left out."
)


class _Hosts:
    """Each check's host, and the machine it is on as its agent's scan has it."""

    def __init__(self, checks: Sequence[Check], scans: dict[UUID, HostNames]) -> None:
        self.names = {check.id: check.display_name for check in checks}
        self.host = {
            check.id: reach.host for check in checks if (reach := reach_of(check))
        }
        nothing = HostNames([])
        self.machine = {
            check.id: scans.get(check.agent_id, nothing).machine(self.host[check.id])
            for check in checks
            if check.id in self.host
        }


class ParentSuggestionCoreService:
    """Suggest parents, and tell of dependents that no longer fit theirs."""

    @staticmethod
    @spanned(ids=("agent_id",))
    async def suggest(
        db: AsyncSession, *, agent_id: UUID | None = None
    ) -> ParentSuggestions:
        """The suggestions for `agent_id`'s checks, or for every agent's."""
        checks = await CheckCRUD.list_run_by_agents(db)
        scans = await JobCRUD.last_completed_results(db, JobType.NETWORK_SCAN)
        # Over every check and every host scanned: off the event loop, reading no more.
        return await asyncio.to_thread(
            ParentSuggestionCoreService.suggested,
            checks,
            scans,
            agent_id,
            # A chain holds heartbeats too, which are not among the checks.
            await CheckDependencyCRUD.links(db),
        )

    @staticmethod
    def suggested(
        checks: Sequence[Check],
        scans: Mapping[UUID, Mapping[str, Any]],
        agent_id: UUID | None,
        links: DependencyLinks | None = None,
    ) -> ParentSuggestions:
        """`suggest`'s answer, from the checks and each agent's last completed scan."""
        hosts = _Hosts(
            checks,
            {
                scanned_by: HostNames(
                    NetworkScanCoreService.scan_hosts(
                        read_result(JobType.NETWORK_SCAN, result)
                    )
                )
                for scanned_by, result in scans.items()
            },
        )
        links = links or DependencyLinks(
            {c.id: c.depends_on_check_id for c in checks if c.depends_on_check_id}
        )
        # The dependents of each, whoever owns them: a set sent back keeps them all.
        children: dict[UUID, list[UUID]] = defaultdict(list)
        for check in checks:
            if check.depends_on_check_id:
                children[check.depends_on_check_id].append(check.id)
        asked = [
            check
            for check in checks
            if check.id in hosts.host
            and check.assignment_mode in (None, AssignmentMode.MANUAL)
            and (agent_id is None or check.agent_id == agent_id)
        ]
        # The first ping check by name on each host, and on each machine.
        by_host: dict[tuple[UUID, str], Check] = {}
        by_machine: dict[tuple[UUID, str], Check] = {}
        for check in sorted(asked, key=lambda check: check.display_name):
            if check.check_type == CheckType.PING and check.enabled:
                by_host.setdefault((check.agent_id, hosts.host[check.id]), check)
                by_machine.setdefault((check.agent_id, hosts.machine[check.id]), check)

        def own_ping(check: Check) -> Check | None:
            """The ping check of the check's machine, one that names its very host
            first."""
            return by_host.get(
                (check.agent_id, hosts.host[check.id])
            ) or by_machine.get((check.agent_id, hosts.machine[check.id]))

        add: dict[UUID, list[SuggestedDependent]] = defaultdict(list)
        by_id = {check.id: check for check in checks}
        refused: list[RefusedLink] = []
        elsewhere: list[ParentElsewhere] = []
        unsure: list[ParentElsewhere] = []
        for check in asked:
            if check.check_type == CheckType.PING:
                continue
            ping = own_ping(check)
            parent = (
                by_id.get(check.depends_on_check_id)
                if check.depends_on_check_id
                else None
            )
            if parent is not None:
                if parent.check_type != CheckType.PING or parent.id not in hosts.host:
                    continue
                ours, theirs = hosts.machine[check.id], hosts.machine[parent.id]
                if ours != theirs:
                    known = is_address(ours) and is_address(theirs)
                    (elsewhere if known else unsure).append(
                        ParentElsewhere(
                            check_id=check.id,
                            name=check.display_name,
                            host=hosts.host[check.id],
                            parent_id=parent.id,
                            parent_name=parent.display_name,
                            parent_host=hosts.host[parent.id],
                            own_ping_id=ping.id if ping else None,
                            own_ping_name=ping.display_name if ping else None,
                        )
                    )
                continue
            if ping is None or not check.enabled:
                continue
            # Judged with the ones suggested before it, as they would all be made.
            why = links.refusal(check.id, ping.id)
            if why is not None:
                refused.append(
                    RefusedLink(check_id=check.id, name=check.display_name, reason=why)
                )
                continue
            links.link(check.id, ping.id)
            matched: Literal["same_host", "scan"] = (
                "same_host" if hosts.host[check.id] == hosts.host[ping.id] else "scan"
            )
            add[ping.id].append(
                SuggestedDependent(
                    check_id=check.id,
                    name=check.display_name,
                    check_type=CheckType(check.check_type),
                    matched_by=matched,
                    needs_admin=check.check_type == SYNTHETIC,
                )
            )

        suggestions = [
            SuggestedParent(
                parent_id=parent_id,
                parent_name=by_id[parent_id].display_name,
                agent_id=by_id[parent_id].agent_id,
                host=hosts.host[parent_id],
                add=added,
                dependent_ids=[
                    *children[parent_id],
                    *(each.check_id for each in added),
                ],
            )
            for parent_id, added in add.items()
        ]
        lists = (suggestions, refused, elsewhere, unsure)
        return ParentSuggestions(
            suggestions=suggestions[:MAX_LISTED],
            not_possible=refused[:MAX_LISTED],
            parent_elsewhere=elsewhere[:MAX_LISTED],
            parent_unsure=unsure[:MAX_LISTED],
            not_listed=sum(max(0, len(each) - MAX_LISTED) for each in lists),
            compared=_COMPARED,
        )
