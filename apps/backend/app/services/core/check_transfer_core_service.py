"""
Check transfer core service - an agent's checks exported, imported, or made in
bulk from URLs.

Import and bulk create can be thousands of inserts, so the request judges what
it can (the agent, the alerts, the size) and queues a maintenance job; the job
re-judges its owner when it runs. A job is keyed by what it asks for: two
different imports for one agent are two jobs, and the same one sent twice
while the first is queued is one.
"""

import asyncio
import json
from collections.abc import Collection, Mapping, Sequence
from typing import Any
from uuid import UUID, uuid5

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_placement import copied_selector
from app.core.dependency_chain import chain_refusal
from app.core.error_summary import error_summary, validation_summary
from app.core.exceptions import (
    AgentNotFoundException,
    CheckBusyException,
    NotFoundException,
    ValidationException,
)
from app.core.latency_limits import require_limits
from app.core.synthetic_guard import SYNTHETIC
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.check_crud import CheckCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.dry_run_crud import DryRunCRUD
from app.models.enum_model import AssignmentMode, ImportMode, MaintenanceJobKind
from app.schemas.check_assertion_schema import require_assertions_bounded
from app.schemas.check_schema import (
    BulkCheckCreateRequest,
    CheckInDB,
    CheckUpdate,
)
from app.schemas.import_export_schema import (
    CheckExport,
    CheckExportDocument,
    CheckExportEntry,
)
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.services.core._check_endpoints import Vetted
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_lookup_core_service import CheckLookupCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.shared.logger import get_logger
from app.shared.secret_reference import refers_alone

logger = get_logger("luxswirl.services.check_transfer")

# The most checks one import or bulk create takes.
TRANSFER_MAX = 10_000

# Names a job by what it asks for, so the same request sent twice while the
# first is queued (a double click, a client's retry) is one job.
_REQUEST_KEYS = UUID("6c0c3b0e-3f69-4f0e-9a39-6f1f7b8f2a51")


def _request_key(
    kind: MaintenanceJobKind, owner_id: UUID, params: dict[str, Any]
) -> UUID:
    body = json.dumps(
        {"kind": kind.value, "owner": str(owner_id), "params": params}, sort_keys=True
    )
    return uuid5(_REQUEST_KEYS, body)


def _or(value: int | None, default: int) -> int:
    """`value`, or `default` when it is unset (a 0 is kept)."""
    return default if value is None else value


def _without_credentials(check: CheckInDB) -> dict[str, Any]:
    """The headers and body an export carries when none is asked for with credentials:
    each that holds nothing but references to secrets, and the names of the others."""
    headers = check.headers or {}
    kept = {name: value for name, value in headers.items() if refers_alone(value)}
    left_out = [f"headers.{name}" for name in headers if name not in kept]
    body = check.body if check.body is None or refers_alone(check.body) else None
    if body != check.body:
        left_out.append("body")
    return {"headers": kept or None, "body": body, "left_out": left_out or None}


def _entry(
    check: CheckInDB, names: dict[UUID, str], *, with_credentials: bool
) -> CheckExportEntry:
    """One check as the export carries it; `names` are its agent's checks by id.

    A parent on the same agent is named, so an import onto another agent
    points at that agent's check of the name; a parent elsewhere is its id.
    """
    parent = check.depends_on_check_id
    parent_name = names.get(parent) if parent is not None else None
    # A check made manual keeps the selector it had, which places it nowhere; one
    # stored to follow a selector it does not have names no placement at all.
    selector = copied_selector(check.agent_selector)
    manual = check.assignment_mode == AssignmentMode.MANUAL
    mode = check.assignment_mode if manual or selector else None
    return CheckExportEntry(
        name=check.display_name,
        check_type=check.check_type,
        target=check.target,
        interval=_or(check.interval_seconds, 60),
        uses_agent_interval=check.interval_seconds is None,
        assignment_mode=mode,
        agent_selector=None if mode in (None, AssignmentMode.MANUAL) else selector,
        timeout=_or(check.timeout_seconds, 5),
        # None stored is none run: the agent reads it as 0.
        retry_attempts=_or(check.retry_attempts, 0),
        enabled=check.enabled,
        description=check.description,
        http_method=check.http_method,
        expected_status=check.expected_status,
        accepted_statuses=check.accepted_statuses,
        assertions=check.assertions,
        keep_failed_answer=check.keep_failed_answer,
        connect_to=check.connect_to,
        tls=check.tls,
        **(
            {"headers": check.headers, "body": check.body, "left_out": None}
            if with_credentials
            else _without_credentials(check)
        ),
        json_path=check.json_path,
        expected_value=check.expected_value,
        tags=check.tags,
        retry_interval_seconds=check.retry_interval_seconds,
        resend_notification_after=check.resend_notification_after,
        latency_warn_ms=check.latency_warn_ms,
        latency_fail_ms=check.latency_fail_ms,
        verify_ssl=check.verify_ssl,
        record_type=check.record_type,
        nameserver=check.nameserver,
        port=check.port,
        expect_value=check.expect_value,
        connection_string=check.connection_string,
        query=check.query,
        script_code=check.script_code,
        script_ref=check.script_ref,
        script_params=check.script_params,
        script_secrets=check.script_secrets,
        depends_on=parent_name,
        depends_on_check_id=parent if parent_name is None else None,
    )


# How many of an import's refused entries its refusal names.
_REFUSED_NAMED = 5


def _require_makeable(checks: Sequence[CheckExport]) -> None:
    """Refuse an import with an entry no check can be made of.

    Raises:
        ValidationException: It names the entries by number and name, and what
            of each is refused.
    """
    refused: list[str] = []
    for number, check in enumerate(checks, start=1):
        try:
            check.as_create()
        except ValidationError as e:
            refused.append(f'Entry {number} ("{check.name}"): {validation_summary(e)}')
        # swallowed-exceptions: what its export left out, which a check it replaces has; one it would make is refused as that entry's error when the import runs
        except ValueError:
            continue
    if refused:
        more = len(refused) - _REFUSED_NAMED
        raise ValidationException(
            "; ".join(refused[:_REFUSED_NAMED])
            + (f"; and {more} more" if more > 0 else "")
        )


def _as_uuid(value: object) -> UUID | None:
    """`value` as a UUID, or None when it is absent or reads as none."""
    if value is None or isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except ValueError:
        return None


class CheckTransferCoreService:
    """Export, import and bulk-create an agent's checks."""

    @staticmethod
    @spanned(ids=("agent_id",))
    async def export_document(
        db: AsyncSession, agent_id: UUID, *, with_credentials: bool = False
    ) -> CheckExportDocument:
        """The agent's checks in the form an import takes back. A header's value and a
        body are left out, and named (`left_out`), unless `with_credentials`, but for
        one whose every credential is a reference to a secret.

        Raises:
            AgentNotFoundException: If there is no such agent
        """
        agent = await AgentCoreService.get_agent(db, agent_id)
        if not agent:
            raise AgentNotFoundException(str(agent_id))
        checks = await CheckCoreService.list_agent_checks(db, agent_id)
        names = {check.id: check.display_name for check in checks}
        return CheckExportDocument(
            agent_id=agent.id,
            agent_name=agent.agent_name,
            agent_hostname=agent.hostname,
            total_checks=len(checks),
            checks=[
                _entry(check, names, with_credentials=with_credentials)
                for check in checks
            ],
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def _judged_import(
        db: AsyncSession,
        agent_id: UUID,
        mode: ImportMode,
        checks: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """What the job of an import of `checks` onto the agent is given, once the
        request may be queued.

        Raises:
            AgentNotFoundException: If there is no such agent
            ValidationException: If there are no checks to import, or more than one
                import takes
        """
        if not checks:
            raise ValidationException("No checks to import")
        if len(checks) > TRANSFER_MAX:
            raise ValidationException(
                f"An import takes at most {TRANSFER_MAX:,} checks; this has {len(checks):,}"
            )
        try:
            require_assertions_bounded(checks)
        except ValueError as e:
            record_exception_in_span(e)
            raise ValidationException(str(e)) from e
        await CheckCoreService.get_admitted_agent(db, agent_id)
        return {"agent_id": str(agent_id), "mode": mode.value, "checks": checks}

    @staticmethod
    @spanned(ids=("agent_id",))
    async def enqueue_import(
        db: AsyncSession,
        owner_id: UUID,
        agent_id: UUID,
        mode: ImportMode,
        checks: list[dict[str, Any]],
    ) -> MaintenanceJobResponse:
        """Queue an import of `checks` onto the agent.

        Each entry is validated when the job runs, and one that is not a check
        is that entry's error. `replace` overwrites a check of the same name;
        `merge` skips it.

        Raises:
            AgentNotFoundException, ValidationException: as `_judged_import` says
        """
        params = await CheckTransferCoreService._judged_import(
            db, agent_id, mode, checks
        )
        job = await MaintenanceJobCoreService.enqueue(
            db,
            kind=MaintenanceJobKind.BULK_CHECK_IMPORT,
            target_id=_request_key(
                MaintenanceJobKind.BULK_CHECK_IMPORT, owner_id, params
            ),
            params=params,
            owner_id=owner_id,
        )
        logger.info(
            "Enqueued bulk_check_import maintenance job",
            extra={
                "agent_id": str(agent_id),
                "check_count": len(checks),
                "mode": mode.value,
                "job_id": str(job.id),
            },
        )
        return job

    @staticmethod
    def _entries_of(checks: list[CheckExport]) -> list[dict[str, Any]]:
        """Entries already held to the export's form, as the job is given them: only
        what each named, since an optional setting it left out is left as the check
        has it, as for the web upload.

        Raises:
            ValidationException: If a setting of an entry is outside what a check
                takes; it names each such entry
        """
        _require_makeable(checks)
        return [check.model_dump(mode="json", exclude_unset=True) for check in checks]

    @staticmethod
    @spanned(ids=("agent_id",))
    async def enqueue_import_checks(
        db: AsyncSession,
        owner_id: UUID,
        agent_id: UUID,
        mode: ImportMode,
        checks: list[CheckExport],
    ) -> MaintenanceJobResponse:
        """Queue an import of checks already held to the export's form.

        Raises:
            AgentNotFoundException: If there is no such agent
            ValidationException: As `_entries_of` and `_judged_import` say; nothing
                is queued
        """
        entries = CheckTransferCoreService._entries_of(checks)
        return await CheckTransferCoreService.enqueue_import(
            db, owner_id, agent_id, mode, entries
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def judge_import_checks(
        db: AsyncSession, agent_id: UUID, mode: ImportMode, checks: list[CheckExport]
    ) -> dict[str, Any]:
        """What `enqueue_import_checks` would give its job, refused as it refuses."""
        entries = CheckTransferCoreService._entries_of(checks)
        return await CheckTransferCoreService._judged_import(
            db, agent_id, mode, entries
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def judge_bulk_create(
        db: AsyncSession,
        agent_id: UUID,
        requests: Sequence[BulkCheckCreateRequest],
        alert_ids: list[UUID],
        *,
        offered_global_ids: Collection[UUID] = (),
    ) -> dict[str, Any]:
        """What the job of a bulk create is given, once the request may be queued.

        Raises:
            AgentNotFoundException: If there is no such agent
            ValidationException: If there are no URLs, the agent takes no
                checks, or an alert does not exist
        """
        if not requests:
            raise ValidationException("No URLs to create checks from")
        if len(requests) > TRANSFER_MAX:
            raise ValidationException(
                f"A bulk create takes at most {TRANSFER_MAX:,} URLs; this has {len(requests):,}"
            )
        for request in requests:
            require_limits(request.latency_warn_ms, request.latency_fail_ms)
        await CheckCoreService.get_admitted_agent(db, agent_id)
        alerts = list(dict.fromkeys(alert_ids))
        for alert_id in alerts:
            try:
                await AlertCoreService.get_alert_by_id(db, alert_id)
            except NotFoundException as exc:
                record_exception_in_span(exc)
                raise ValidationException(f"No alert has the id {alert_id}") from None
        return {
            "agent_id": str(agent_id),
            "requests": [r.model_dump(mode="json") for r in requests],
            "alert_ids": [str(a) for a in alerts],
            "switched_off_alert_ids": sorted(
                str(a) for a in set(offered_global_ids) - set(alerts)
            ),
        }

    @staticmethod
    @spanned(ids=("agent_id",))
    async def enqueue_bulk_create(
        db: AsyncSession,
        owner_id: UUID,
        agent_id: UUID,
        requests: Sequence[BulkCheckCreateRequest],
        alert_ids: list[UUID],
        *,
        offered_global_ids: Collection[UUID] = (),
    ) -> MaintenanceJobResponse:
        """Queue one check per URL on the agent, each given the alerts. A global
        alert covers them unless it was offered and left out of `alert_ids`:
        that one is switched off for each.

        Raises:
            AgentNotFoundException, ValidationException: as `judge_bulk_create` says
        """
        params = await CheckTransferCoreService.judge_bulk_create(
            db,
            agent_id,
            requests,
            alert_ids,
            offered_global_ids=offered_global_ids,
        )
        job = await MaintenanceJobCoreService.enqueue(
            db,
            kind=MaintenanceJobKind.BULK_CHECK_CREATE,
            target_id=_request_key(
                MaintenanceJobKind.BULK_CHECK_CREATE, owner_id, params
            ),
            params=params,
            owner_id=owner_id,
        )
        logger.info(
            "Enqueued bulk_check_create maintenance job",
            extra={
                "agent_id": str(agent_id),
                "count": len(requests),
                "job_id": str(job.id),
            },
        )
        return job

    @staticmethod
    def _entry_names(entries: Sequence[Mapping[str, Any]]) -> set[str]:
        """The names `entries` are imported under (as `CheckExport` reads them,
        stripped); an entry that cannot be read as a check, whatever fails, is
        that entry's error later, as the import's loop catches it, and names
        nothing here."""
        names: set[str] = set()
        for raw in entries:
            # swallowed-exceptions: an entry that cannot be read names no check; the import's loop reports it as that entry's error when it reads it again
            try:
                names.add(CheckExport.model_validate(raw).name)
            except Exception:
                continue
        return names

    @staticmethod
    @spanned(ids=("agent_id",))
    async def _looked_up(
        db: AsyncSession,
        agent_id: UUID,
        checks: Sequence[Mapping[str, Any]],
        *,
        overwrite: bool,
        in_request: bool,
    ) -> Vetted:
        """What the import will ask of its hosts' names, looked up. The agent's checks
        are read as they are now, and again once the import holds them."""
        stored = await CheckCRUD.list_for_agent(db, agent_id)
        endpoints = await asyncio.to_thread(
            CheckLookupCoreService.import_endpoints,
            checks,
            {check.display_name: check for check in stored},
            overwrite=overwrite,
        )
        return await CheckLookupCoreService.look_up(
            db, endpoints, in_request=in_request
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def bulk_import_checks(
        db: AsyncSession,
        agent_id: UUID,
        checks: Sequence[Mapping[str, Any]],
        overwrite: bool,
        *,
        actor_is_admin: bool,
        vetted: Vetted | None = None,
        in_request: bool = False,
    ) -> dict[str, Any]:
        """Import checks for an agent: the ONE import, run by the web upload's
        worker job.

        Each entry is validated on its own: one that is not a valid check (an
        unknown type or method from an older export) is an error for that check,
        never a refusal of the whole import. `overwrite` replaces an existing
        check of the same name, changing only the settings the entry names (one
        named as null is cleared, so an export restores the check it was made
        from); otherwise it is skipped. `actor_is_admin` is the caller's
        authority, as for a single create: a synthetic check is refused unless
        it is True. Every host the entries connect to is looked up before anything is
        held, `in_request` for so long alone, unless the caller did (`vetted`).

        Each entry runs in its own savepoint, so one that fails (even in the
        database) leaves the rest to commit. A parent an entry names is linked
        after every entry is made; its check stays when it cannot be. Builds the
        CheckCreate / CheckUpdate DTOs here, so routers don't marshal schemas. The
        agent must take checks. Returns {created, updated, skipped, errors,
        not_linked, outcomes}: `errors` names the entries whose check was not made or
        changed, `not_linked` those whose check was, and whose parent could not be
        linked, and `outcomes` each other entry's name and what became of it.
        """
        counts = {"created": 0, "updated": 0, "skipped": 0}
        errors: list[dict[str, str]] = []
        outcomes: list[tuple[str, str]] = []
        if vetted is None:
            vetted = await CheckTransferCoreService._looked_up(
                db, agent_id, checks, overwrite=overwrite, in_request=in_request
            )

        # An import that makes a synthetic check placed by selector holds the
        # placement lock from its start, before anything else: one naming the
        # placement, or, overwriting, one retyping a check placed by selector
        # (stored under the entry's name as the import reads it, or made by an
        # entry of the same file), and any overwrite while the agent owns one;
        # an entry whose check became one meanwhile is that entry's busy error.
        synthetic_entries = [
            raw for raw in checks if raw.get("check_type") == SYNTHETIC
        ]
        makes_synthetic = bool(synthetic_entries)
        if (
            any(
                raw.get("assignment_mode") not in (None, AssignmentMode.MANUAL)
                for raw in synthetic_entries
            )
            or (
                overwrite
                and makes_synthetic
                and any(
                    raw.get("assignment_mode") not in (None, AssignmentMode.MANUAL)
                    for raw in checks
                )
            )
            or (
                overwrite
                and await CheckCRUD.any_placed_by_selector(db, agent_id=agent_id)
            )
            or (
                overwrite
                and await CheckCRUD.any_by_selector_named(
                    db,
                    agent_id,
                    CheckTransferCoreService._entry_names(synthetic_entries),
                )
            )
        ) and not await CheckCRUD.hold_placement(db):
            raise CheckBusyException()
        # One bulk check write at a time (an import, a bulk delete of checks,
        # an agent delete), after the placement lock and before any other:
        # each links or removes checks whose parents or dependents can sit on
        # another agent, so two at once would cross.
        if not await CheckCRUD.hold_bulk_check_writes(db):
            raise CheckBusyException()
        # A second import or bulk create for the agent waits for this one's
        # end, then reads the names it made. An agent that takes no checks
        # keeps the ones it has, too.
        await CheckCoreService.hold_check_names(db, agent_id)
        # An import that makes a synthetic check holds the agent's synthetic
        # guard from its start, before any entry's row is written.
        if makes_synthetic and not await CheckCRUD.hold_synthetic_guard(db, {agent_id}):
            raise CheckBusyException()
        existing = await CheckCoreService.list_checks_for_agent(db, agent_id)
        # Their ids alone: an entry refused in its savepoint expires every row read.
        existing_map = {c.display_name: c.id for c in existing}
        # Before any entry's row: the dependency lock on every parent its
        # entries name, as a single delete of one takes it before its row,
        # so the link pass never waits for a parent's lock while holding an
        # entry a delete that moves it waits for. Never on the entries
        # themselves, so a write pointing a check at an entry goes through.
        # And on every existing entry it will link or unlink (an overwritten
        # entry that names its parent, or none): a delete or edit of that
        # entry takes the lock before its row, so the import never holds the
        # row while it waits for the lock. And on every one it overwrites that
        # is in a chain, whatever the entry names, as a delete takes it: one
        # holds a check, then those that depend on it, in no order of ids.
        overwritten: set[UUID] = set()
        if overwrite:
            names = CheckTransferCoreService._entry_names(checks)
            overwritten = {existing_map[name] for name in names & existing_map.keys()}
        if not await CheckDependencyCRUD.hold_dependency(
            db,
            CheckTransferCoreService._named_parent_ids(checks, existing_map)
            | (
                CheckTransferCoreService._linked_entry_ids(checks, existing_map)
                | (await CheckDependencyCRUD.links(db)).linked(overwritten)
                if overwritten
                else set()
            ),
            in_bulk_write=True,
        ):
            raise CheckBusyException()
        # Every row it overwrites is held at once, in id order as every writer of
        # many checks holds them: the file's own order is any.
        await CheckCRUD.get_locked_by_ids(db, overwritten)
        # Entries that name a parent, linked once every entry is made.
        to_link: list[CheckExport] = []

        for raw in checks:
            await DryRunCRUD.give_way(db)
            name = str(raw.get("name") or "unknown")
            # swallowed-exceptions: one entry's failure is that entry's error, kept for the caller; its savepoint keeps the rest of the import committable
            try:
                check_data = CheckExport.model_validate(raw)
                async with db.begin_nested():
                    outcome = await CheckTransferCoreService._import_one(
                        db,
                        agent_id,
                        check_data,
                        existing_map,
                        overwrite=overwrite,
                        actor_is_admin=actor_is_admin,
                        vetted=vetted,
                    )
            except Exception as e:
                record_exception_in_span(e)
                DryRunCRUD.end_if_busy(db, e)
                errors.append({"check": name, "error": error_summary(e)})
                logger.exception("Error importing check", extra={"check_name": name})
                continue
            counts[outcome] += 1
            outcomes.append((check_data.name, outcome))
            if outcome != "skipped" and check_data.names_parent():
                to_link.append(check_data)

        not_linked = await CheckTransferCoreService._link_parents(
            db, to_link, existing_map
        )

        created, updated, skipped = (
            counts["created"],
            counts["updated"],
            counts["skipped"],
        )
        if created or updated:
            await CheckCoreService.mark_checks_changed(db, agent_id)
        return {
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
            "not_linked": not_linked,
            "outcomes": outcomes,
        }

    @staticmethod
    @spanned(ids=("agent_id",))
    async def _import_one(
        db: AsyncSession,
        agent_id: UUID,
        check_data: CheckExport,
        existing_map: dict[str, UUID],
        *,
        overwrite: bool,
        actor_is_admin: bool,
        vetted: Vetted,
    ) -> str:
        """Import one entry; "created", "updated" or "skipped".

        A check the import creates joins `existing_map`, so a name met again
        in the same import is skipped or overwritten, never made twice.
        """
        existing_id = existing_map.get(check_data.name)
        if existing_id is not None:
            if not overwrite:
                return "skipped"
            stored = await CheckCoreService.get_check_by_id(db, existing_id)
            check_data = check_data.with_kept(stored)
            settings = check_data.settings(named_only=True)
            if check_data.asks_own_interval() and stored.interval_seconds is None:
                settings["interval_seconds"] = check_data.interval
            await CheckCoreService.update_check(
                db,
                existing_id,
                CheckUpdate.model_validate(settings),
                actor_is_admin=actor_is_admin,
                skip_config_update=True,
                guarded=False,
                agent_id=agent_id,
                vetted=vetted,
            )
            return "updated"
        made = await CheckCoreService.create_check(
            db,
            agent_id,
            check_data.as_create(),
            skip_config_update=True,
            actor_is_admin=actor_is_admin,
            vetted=vetted,
        )
        existing_map[check_data.name] = made.id
        return "created"

    @staticmethod
    def _linked_entry_ids(
        checks: Sequence[Mapping[str, Any]], existing_map: dict[str, UUID]
    ) -> set[UUID]:
        """The agent's existing checks an overwriting import will link or
        unlink: each entry that says what it depends on (`depends_on` or
        `depends_on_check_id`, a null included), by its stripped name."""
        return {
            existing_map[name]
            for name in (
                str(raw.get("name") or "").strip()
                for raw in checks
                if "depends_on" in raw or "depends_on_check_id" in raw
            )
            if name in existing_map
        }

    @staticmethod
    def _named_parent_ids(
        checks: Sequence[Mapping[str, Any]], existing_map: dict[str, UUID]
    ) -> set[UUID]:
        """The parents an import's entries name: by id (`depends_on_check_id`,
        those that read as UUIDs) and by name (`depends_on`, stripped as an
        entry's names are), those the agent has."""
        by_id = {_as_uuid(raw.get("depends_on_check_id")) for raw in checks}
        by_name = {
            existing_map[name]
            for name in (
                str(raw["depends_on"]).strip()
                for raw in checks
                if raw.get("depends_on") is not None
            )
            if name in existing_map
        }
        return {parent_id for parent_id in by_id if parent_id is not None} | by_name

    @staticmethod
    @spanned()
    async def _link_parents(
        db: AsyncSession,
        entries: Sequence[CheckExport],
        existing_map: dict[str, UUID],
    ) -> list[dict[str, str]]:
        """Point the imported checks at the parents their entries name, or at none;
        returns each that could not be, with why. It runs after every entry is made
        or changed (so judged, and its row held), and a parent anywhere in the file
        is found.

        The file is judged whole, on the links as they will be: an entry whose
        parent can be nobody's is set aside, every link the others change is taken
        away, and only then is each wanted one judged, so links that make valid
        chains together are made whatever their order in the file. Of entries that
        contradict each other the first in the file is taken. One refused keeps the
        parent it had where that still makes a chain.
        """
        if not entries:
            return []
        # The last lock this takes: every row a link reads or writes is held, or
        # kept from a delete by the dependency locks the import took at its start.
        # The links are written in one flush, so it is not held for long.
        if not await CheckDependencyCRUD.hold_dependency_chains(db):
            raise CheckBusyException()
        links = await CheckDependencyCRUD.links(db)
        # A name met twice is one check, and its last entry says.
        wanted = {existing_map[entry.name]: entry for entry in entries}
        named = {
            check_id: (
                existing_map.get(entry.depends_on)
                if entry.depends_on is not None
                else entry.depends_on_check_id
            )
            for check_id, entry in wanted.items()
        }
        linkable = await CheckDependencyCRUD.linkable_among(
            db, {parent_id for parent_id in named.values() if parent_id is not None}
        )
        refused: dict[UUID, str] = {}
        changes: dict[UUID, UUID | None] = {}
        for check_id, parent_id in named.items():
            why = CheckTransferCoreService._no_parent(
                wanted[check_id], check_id, parent_id, linkable
            )
            if why is not None:
                refused[check_id] = why
            elif parent_id != links.parent(check_id):
                changes[check_id] = parent_id
        had = {check_id: links.parent(check_id) for check_id in changes}
        for check_id in changes:
            links.cut(check_id)
        for check_id, parent_id in changes.items():
            if parent_id is None:
                continue
            why = links.refusal(check_id, parent_id)
            if why is None:
                links.link(check_id, parent_id)
            else:
                refused[check_id] = why
        # Once every wanted link is judged, so what a refused entry gets back never
        # stands in the way of one the file asks for.
        for check_id in changes:
            before = had[check_id]
            if (
                check_id in refused
                and before is not None
                and links.refusal(check_id, before) is None
            ):
                links.link(check_id, before)
        await CheckCRUD.set_parents(
            db,
            {
                check_id: links.parent(check_id)
                for check_id in changes
                if links.parent(check_id) != had[check_id]
            },
        )
        return [
            {
                "check": wanted[check_id].name,
                "error": why
                + (
                    "; it keeps the parent it had"
                    if links.parent(check_id) is not None
                    else "; it depends on nothing"
                ),
            }
            for check_id, why in refused.items()
        ]

    @staticmethod
    def _no_parent(
        entry: CheckExport,
        check_id: UUID,
        parent_id: UUID | None,
        linkable: Collection[UUID],
    ) -> str | None:
        """Why the parent the entry names can be no check's, or not this one's,
        whatever else the file says; None when it can, or it names none."""
        if entry.depends_on is not None and parent_id is None:
            return f"It depends on {entry.depends_on!r}, which this agent does not have"
        if parent_id is None:
            return None
        if parent_id not in linkable:
            return (
                f"Parent check {parent_id} not found: there is none, or it is a "
                "heartbeat, which no check depends on"
            )
        return chain_refusal(check_id, [parent_id], 1)
