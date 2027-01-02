"""
Scan template core service - a completed scan's hosts and ports made into checks by rule.

The plan is the entries of an import (`CheckExport`), and the import makes them: each in
its own savepoint, a name the agent has skipped, every parent linked at the end under the
locks and the chain rules an import holds. An entry of a plan is a ping, http, tcp or
dns check, which an editor makes.
"""

import asyncio
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_reach import HostNames, one_host, reach_of
from app.core.exceptions import SlowNamesException, ValidationException
from app.core.job_result import read_result
from app.core.scan_check_names import (
    CATEGORY_PREFIX,
    DNS_ASKED,
    DNS_PORT,
    check_name,
    port_category,
    port_check_names,
    web_url,
)
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.check_crud import CheckCRUD
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode, CheckType, DnsRecordType, JobType
from app.schemas.admin_job_schema import AdminJobChecks, JobChecksCreated
from app.schemas.scan_template_schema import ScanRule, ScanTemplate
from app.schemas.setting_schema import CheckDefaults
from app.services.core._check_endpoints import Endpoint
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_lookup_core_service import CheckLookupCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.network_scan_core_service import NetworkScanCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.tcp_target import join_host_port

# The most checks one call plans: they are made in the request.
TEMPLATE_MAX = 1_000
# How many refused checks an answer names.
_ERRORS_NAMED = 10


class _Plan:
    """The entries to import, and what the agent has already."""

    def __init__(
        self,
        data: AdminJobChecks,
        template: ScanTemplate,
        defaults: CheckDefaults,
        names: HostNames,
        running: Sequence[Check],
        taken: Collection[str],
    ) -> None:
        self._data = data
        self._template = template
        self._defaults = defaults
        self._names = names
        self._taken = set(taken)
        # Where each check the agent runs connects, whatever it is called, and the ping
        # check of each machine that this agent alone runs, and does: one switched off
        # quiets nothing, and one placed by a selector is down when any of its agents
        # says so.
        self._watched: set[tuple[str, str, int | None]] = set()
        self._ping: dict[str, str] = {}
        for check in running:
            if reach := reach_of(check):
                machine = names.machine(reach.host)
                self._watched.add((check.check_type, machine, reach.port))
                if (
                    check.check_type == CheckType.PING
                    and check.enabled
                    and check.agent_id == data.agent_id
                    and check.assignment_mode == AssignmentMode.MANUAL
                ):
                    self._ping.setdefault(machine, check.display_name)
        self.entries: list[dict[str, Any]] = []
        self.skipped = 0
        # What each entry has looked up, by its place in `entries`: its host, and the
        # name a dns check asks for.
        self.asks: list[tuple[Endpoint, ...]] = []
        # The rule that takes each port, or each category: the first that names it.
        self._of_port: dict[int, tuple[int, ScanRule]] = {}
        self._of_category: dict[str | None, tuple[int, ScanRule]] = {}
        for number, rule in enumerate(template.rules):
            for port in rule.ports or ():
                self._of_port.setdefault(port, (number, rule))
            if rule.category:
                self._of_category.setdefault(rule.category, (number, rule))

    @spanned()
    def take(self, hosts: Iterable[dict[str, Any]]) -> None:
        """Plan the checks of each host."""
        for host in hosts:
            self._take(host)

    def _take(self, host: dict[str, Any]) -> None:
        """Plan the checks of one host."""
        name = one_host(host["hostname"])
        if self._template.named_by == "address" or not (
            name and (host["ip"] is None or self._names.trusted(name))
        ):
            name = None
        shown = name or host["ip"]
        machine = one_host(host["ip"]) or name
        if not shown or not machine:
            return
        # The host's ping check before its ports', which name it.
        if (ping := self._of_category.get("host")) and self._add(
            ping[1],
            {
                "name": check_name("ping", shown),
                "check_type": CheckType.PING,
                "target": shown,
            },
            (shown,),
            machine,
            None,
        ):
            self._ping[machine] = check_name("ping", shown)
        for port in sorted(set(host["open_ports"])):
            category = port_category(port)
            named = [
                each
                for each in (self._of_port.get(port), self._of_category.get(category))
                if each
            ]
            if named:
                _, rule = min(named, key=lambda each: each[0])
                self._add_port(rule, category, shown, host["ip"], machine, port)

    def _add_port(
        self,
        rule: ScanRule,
        category: str,
        shown: str,
        address: str | None,
        machine: str,
        port: int,
    ) -> None:
        # The names the port's fitting check may have already, its own first.
        known = port_check_names(shown, port, address)
        if port == DNS_PORT and address and rule.check_type is None:
            # A server is asked by its address, for a name: an open port says less.
            self._add(
                rule,
                {
                    "name": known[0],
                    "check_type": CheckType.DNS,
                    "target": DNS_ASKED,
                    "nameserver": address,
                    "record_type": DnsRecordType.A,
                },
                (address, DNS_ASKED),
                machine,
                port,
                known,
            )
            return
        if rule.makes == "http":
            prefix, target = CATEGORY_PREFIX["web"], web_url(shown, port)
            if rule.scheme:
                target = f"{rule.scheme}://{target.partition('://')[2]}"
        else:
            # A web port asked for as tcp is not named as its http check is.
            own = category if category != "web" else "other"
            prefix, target = CATEGORY_PREFIX[own], join_host_port(shown, port)
        name = check_name(prefix, shown, port)
        made = {"name": name, "check_type": rule.makes, "target": target}
        # A rule that names the type asks for that check, whatever else watches the port.
        stands_for = known if rule.check_type is None and name == known[0] else ()
        self._add(rule, made, (shown,), machine, port, stands_for)

    def _add(
        self,
        rule: ScanRule,
        made: Mapping[str, Any],
        asks: Sequence[str],
        machine: str,
        port: int | None,
        known: Collection[str] = (),
    ) -> bool:
        """Plan the check `made` names, unless the agent runs, or the plan has, it by
        name (its own or one of `known`) or by where it connects."""
        name = made["name"]
        watched = (made["check_type"], machine, port)
        if not self._taken.isdisjoint({name, *known}) or watched in self._watched:
            self.skipped += 1
            return False
        self._taken.add(name)
        self._watched.add(watched)
        data, defaults = self._data, self._defaults
        entry: dict[str, Any] = {
            **made,
            "interval": rule.interval_seconds
            or data.interval_seconds
            or defaults.interval_seconds,
            "timeout": rule.timeout_seconds
            or data.timeout_seconds
            or defaults.timeout_seconds,
            "retry_attempts": next(
                attempts
                for attempts in (
                    rule.retry_attempts,
                    data.retry_attempts,
                    defaults.retry_attempts,
                )
                if attempts is not None
            ),
            "tags": list(dict.fromkeys([*data.tags, *rule.tags])),
        }
        if rule.makes == "http":
            entry["expected_status"] = (
                rule.expected_status or data.expected_status or defaults.expected_status
            )
            entry["verify_ssl"] = next(
                verify
                for verify in (rule.verify_ssl, data.verify_ssl, defaults.verify_ssl)
                if verify is not None
            )
        if port is not None and self._template.under_ping and machine in self._ping:
            entry["depends_on"] = self._ping[machine]
        self.entries.append(entry)
        self.asks.append(tuple((ask, False) for ask in asks))
        return True


class ScanTemplateCoreService:
    """Make a scan's checks by template."""

    @staticmethod
    @spanned()
    async def create(
        db: AsyncSession,
        result: Mapping[str, Any] | None,
        data: AdminJobChecks,
        template: ScanTemplate,
    ) -> tuple[JobChecksCreated, list[str]]:
        """Make the checks `template` asks of `result`, a completed scan's; with the
        names of those made.

        Raises:
            ValidationException: The plan is of more than TEMPLATE_MAX checks, an
                address asked for is not in the scan, or the hosts' names took too long
                to look up; none is made
            CheckBusyException: Another write holds the agent's checks
        """
        agent = await AgentCoreService.get_agent_by_id(db, data.agent_id)
        # A scan can hold 65,536 hosts: planned off the event loop, reading no more.
        plan = await asyncio.to_thread(
            _planned,
            result,
            data,
            template,
            await SettingsCoreService.get_check_defaults(db),
            await AgentAssignmentCoreService.checks_placed_here(db, agent),
            await CheckCRUD.display_names_for_agent(db, agent.id),
        )
        if len(plan.entries) > TEMPLATE_MAX:
            raise ValidationException(
                f"One call makes at most {TEMPLATE_MAX:,} checks by template; this one "
                f"would make {len(plan.entries):,}. Name some of the hosts, or fewer rules"
            )
        # Looked up before the import takes the lock that every other waits for.
        try:
            judged = await CheckLookupCoreService.look_up(
                db, [ask for asks in plan.asks for ask in asks], in_request=True
            )
        except SlowNamesException as exc:
            record_exception_in_span(exc)
            raise ValidationException(
                "The hosts' names took too long to look up, and no check was made. Name "
                'fewer of the hosts, or have the checks go by address (named_by "address")'
            ) from None
        planned = [
            (entry, next(filter(None, (judged[ask] for ask in asks)), None))
            for entry, asks in zip(plan.entries, plan.asks, strict=True)
        ]
        made = await _import(
            db, data.agent_id, [entry for entry, blocked in planned if blocked is None]
        )
        refused = [
            {"check": entry["name"], "error": blocked}
            for entry, blocked in planned
            if blocked is not None
        ] + made["errors"]
        return (
            JobChecksCreated(
                created=made["created"],
                skipped=plan.skipped + made["skipped"],
                refused=len(refused),
                errors=[
                    MaintenanceJobCoreService.readable_error(
                        f"{e['check']}: {e['error']}"
                    )
                    for e in [*refused, *made["not_linked"]][:_ERRORS_NAMED]
                ],
            ),
            [name for name, outcome in made["outcomes"] if outcome == "created"],
        )


def _planned(
    result: Mapping[str, Any] | None,
    data: AdminJobChecks,
    template: ScanTemplate,
    defaults: CheckDefaults,
    running: Sequence[Check],
    taken: Collection[str],
) -> _Plan:
    """The plan for the hosts the template is for: `running` are the checks placed on
    the agent, and `taken` the names of its own."""
    hosts = NetworkScanCoreService.scan_hosts(
        read_result(JobType.NETWORK_SCAN, result or {})
    )
    plan = _Plan(data, template, defaults, HostNames(hosts), running, taken)
    plan.take(_asked(hosts, template))
    return plan


async def _import(
    db: AsyncSession, agent_id: UUID, entries: list[dict[str, Any]]
) -> dict[str, Any]:
    if not entries:
        return {
            "created": 0,
            "skipped": 0,
            "errors": [],
            "not_linked": [],
            "outcomes": [],
        }
    return await CheckTransferCoreService.bulk_import_checks(
        db,
        agent_id,
        entries,
        overwrite=False,
        actor_is_admin=False,
        # Each host is, on its own; its entries' targets add a port or a scheme.
        vetted={
            (address, False): None
            for entry in entries
            for address in (entry["target"], entry.get("nameserver"))
            if address
        },
    )


def _asked(hosts: list[dict[str, Any]], template: ScanTemplate) -> list[dict[str, Any]]:
    """The hosts the template is for.

    Raises:
        ValidationException: It names an address the scan did not find
    """
    if template.hosts is None:
        return hosts
    asked = {one_host(str(address)) for address in template.hosts}
    found = [host for host in hosts if one_host(host["ip"]) in asked]
    missing = asked - {one_host(host["ip"]) for host in found}
    if missing:
        raise ValidationException(
            f"The scan did not find {', '.join(sorted(filter(None, missing))[:5])}"
        )
    return found
