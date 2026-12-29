"""
Scan template core service - a completed scan's hosts and ports made into checks by rule.

The plan is the entries of an import (`CheckExport`), and the import makes them: each in
its own savepoint, a name the agent has skipped, every parent linked at the end under the
locks and the chain rules an import holds. An entry of a plan is a ping, http or tcp
check, which an editor makes.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_reach import HostNames, one_host, reach_of
from app.core.exceptions import ValidationException
from app.core.job_result import read_result
from app.core.scan_check_names import (
    CATEGORY_PREFIX,
    check_name,
    port_category,
    web_url,
)
from app.models.check_model import Check
from app.models.enum_model import CheckType, JobType
from app.schemas.admin_job_schema import AdminJobChecks, JobChecksCreated
from app.schemas.job_schema import JobResponse
from app.schemas.scan_template_schema import ScanRule, ScanTemplate
from app.schemas.setting_schema import CheckDefaults
from app.services.core.check_core_service import CheckCoreService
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
        existing: Sequence[Check],
    ) -> None:
        self._data = data
        self._template = template
        self._defaults = defaults
        self._names = names
        self._taken = {check.display_name for check in existing}
        # Where each check the agent has connects, whatever it is called, and the ping
        # check of each machine.
        self._watched: set[tuple[str, str, int | None]] = set()
        self._ping: dict[str, str] = {}
        for check in existing:
            if reach := reach_of(check):
                machine = names.machine(reach.host)
                self._watched.add((check.check_type, machine, reach.port))
                if check.check_type == CheckType.PING:
                    self._ping.setdefault(machine, check.display_name)
        self.entries: list[dict[str, Any]] = []
        self.skipped = 0

    def take(self, host: dict[str, Any]) -> None:
        """Plan the checks of one host."""
        name = one_host(host["hostname"])
        if self._template.named_by == "address" or name in self._names.shared:
            name = None
        shown = name or host["ip"]
        machine = one_host(host["ip"]) or name
        if not shown or not machine:
            return
        rules = self._template.rules
        # The host's ping check before its ports', which name it.
        for rule in rules:
            if rule.category == "host":
                if self._add(rule, check_name("ping", shown), shown, machine, None):
                    self._ping[machine] = check_name("ping", shown)
                break
        for port in sorted(set(host["open_ports"])):
            category = port_category(port)
            for rule in rules:
                if port in rule.ports if rule.ports else rule.category == category:
                    self._add_port(rule, category, shown, machine, port)
                    break

    def _add_port(
        self, rule: ScanRule, category: str, shown: str, machine: str, port: int
    ) -> None:
        if rule.makes == "http":
            prefix, target = CATEGORY_PREFIX["web"], web_url(shown, port)
        else:
            # A web port asked for as tcp is not named as its http check is.
            own = category if category != "web" else "other"
            prefix, target = CATEGORY_PREFIX[own], join_host_port(shown, port)
        self._add(rule, check_name(prefix, shown, port), target, machine, port)

    def _add(
        self, rule: ScanRule, name: str, target: str, machine: str, port: int | None
    ) -> bool:
        """Plan one check, unless the agent, or the plan, has it by name or by where it
        connects."""
        watched = (rule.makes, machine, port)
        if name in self._taken or watched in self._watched:
            self.skipped += 1
            return False
        self._taken.add(name)
        self._watched.add(watched)
        data, defaults = self._data, self._defaults
        entry: dict[str, Any] = {
            "name": name,
            "check_type": rule.makes,
            "target": target,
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
        return True


class ScanTemplateCoreService:
    """Make a scan's checks by template."""

    @staticmethod
    async def create(
        db: AsyncSession, job: JobResponse, data: AdminJobChecks, template: ScanTemplate
    ) -> JobChecksCreated:
        """Make the checks `template` asks of `job`, a completed scan.

        Raises:
            ValidationException: The plan is of more than TEMPLATE_MAX checks, or an
                address asked for is not in the scan; none is made
            CheckBusyException: Another write holds the agent's checks
        """
        hosts = NetworkScanCoreService.scan_hosts(
            read_result(JobType.NETWORK_SCAN, job.result or {})
        )
        names = HostNames(hosts)
        plan = _Plan(
            data,
            template,
            await SettingsCoreService.get_check_defaults(db),
            names,
            await CheckCoreService.list_checks_for_agent(db, data.agent_id),
        )
        for host in _asked(hosts, template):
            plan.take(host)
        if len(plan.entries) > TEMPLATE_MAX:
            raise ValidationException(
                f"One call makes at most {TEMPLATE_MAX:,} checks by template; this one "
                f"would make {len(plan.entries):,}. Name some of the hosts, or fewer rules"
            )
        made = await _import(db, data.agent_id, plan.entries)
        return JobChecksCreated(
            created=made["created"],
            skipped=plan.skipped + made["skipped"],
            refused=len(made["errors"]),
            errors=[
                MaintenanceJobCoreService.readable_error(f"{e['check']}: {e['error']}")
                for e in [*made["errors"], *made["not_linked"]][:_ERRORS_NAMED]
            ],
        )


async def _import(
    db: AsyncSession, agent_id: UUID, entries: list[dict[str, Any]]
) -> dict[str, Any]:
    if not entries:
        return {"created": 0, "skipped": 0, "errors": [], "not_linked": []}
    return await CheckTransferCoreService.bulk_import_checks(
        db, agent_id, entries, overwrite=False, actor_is_admin=False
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
