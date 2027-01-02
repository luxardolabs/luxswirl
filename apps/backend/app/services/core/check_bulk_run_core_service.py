"""What a queued bulk create or bulk modify does with the params its request was judged
into. The maintenance job runs it to keep what it did, and a dry run to be told what the
job would do, so the two never judge apart."""

import asyncio
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    AgentNotFoundException,
    NotFoundException,
    NothingCreatedException,
    ValidationException,
)
from app.core.telemetry import record_exception_in_span, spanned
from app.models.enum_model import BulkCheckOutcome
from app.schemas.check_schema import (
    BulkCheckCreateRequest,
    BulkCheckCreateResponse,
    BulkCheckResult,
    CheckUpdate,
)
from app.schemas.check_tag_edit_schema import TagEdit
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_lookup_core_service import CheckLookupCoreService


async def _assign_alert(
    db: AsyncSession, alert_id: UUID, check_ids: list[UUID]
) -> str | None:
    """Put the alert on the checks; the error to report when it was deleted after
    the job was queued, which is no reason to undo what the job did."""
    try:
        await AlertCoreService.get_alert_by_id(db, alert_id)
    except NotFoundException:
        return f"Alert {alert_id} no longer exists; it was not assigned"
    await AlertCoreService.bulk_assign_to_checks(db, alert_id, check_ids)
    return None


def _validated(
    raw_requests: list[dict[str, Any]],
) -> tuple[list[BulkCheckCreateRequest], list[int], dict[int, BulkCheckResult]]:
    """Each entry validated on its own: the requests that pass, the entry number of
    each, and each one refused by its number, its error naming its fields but never
    repeating what they held."""
    requests: list[BulkCheckCreateRequest] = []
    entries: list[int] = []
    refused: dict[int, BulkCheckResult] = {}
    for number, raw in enumerate(raw_requests, start=1):
        try:
            requests.append(BulkCheckCreateRequest.model_validate(raw))
            entries.append(number)
        except ValidationError as exc:
            fields = sorted({".".join(map(str, e["loc"])) for e in exc.errors()})
            refused[number] = BulkCheckResult(
                url="",
                status=BulkCheckOutcome.FAILED,
                error=f"Entry {number} refused: {', '.join(fields)}",
            )
    return requests, entries, refused


class CheckBulkRunCoreService:
    """Do what a bulk create or modify was queued for."""

    @staticmethod
    @spanned()
    async def run_modify(
        db: AsyncSession, params: dict[str, Any], *, actor_is_admin: bool
    ) -> dict[str, Any]:
        """`CheckCoreService.bulk_modify`'s outcome, its alert put on the checks it changed:
        never on one it refused. `alert_error` says that the alert is gone; it is one of
        the `errors` too."""
        alert_id = params.get("alert_id")
        new_agent_id = params.get("new_agent_id")
        result = await CheckCoreService.bulk_modify(
            db=db,
            check_ids=[UUID(str(check_id)) for check_id in params["check_ids"]],
            update_data=CheckUpdate(**(params.get("update_fields") or {})),
            new_agent_id=UUID(new_agent_id) if new_agent_id else None,
            actor_is_admin=actor_is_admin,
            tag_edit=TagEdit(
                tuple(params.get("add_tags") or ()),
                tuple(params.get("remove_tags") or ()),
            ),
        )
        alert_error = None
        changed = result["changed_ids"]
        if alert_id and changed:
            if alert_id == "__clear__":
                await AlertCoreService.bulk_clear_from_checks(db, changed)
            else:
                alert_error = await _assign_alert(db, UUID(alert_id), changed)
        if alert_error:
            result["errors"].append(alert_error)
        return {**result, "alert_error": alert_error}

    @staticmethod
    @spanned()
    async def run_create(
        db: AsyncSession, params: dict[str, Any], *, in_request: bool = False
    ) -> dict[str, Any]:
        """The counts of a bulk create and its `errors`, each naming its entry by number,
        with `results`, every entry's own outcome by that number. `in_request`, its hosts'
        names are looked up for so long alone.

        Raises:
            NothingCreatedException: The agent is gone or takes no checks; it says which.
        """
        requests, entries, results = _validated(params["requests"])
        refused = [result.error or "" for result in results.values()]
        made = BulkCheckCreateResponse(total=0, succeeded=0, failed=0, results=[])
        if requests:
            # Before anything is held: whoever waits for the agent waits for no name.
            vetted = await CheckLookupCoreService.look_up(
                db,
                await asyncio.to_thread(
                    CheckLookupCoreService.create_endpoints_of,
                    requests,
                    CheckLookupCoreService.bulk_create,
                ),
                in_request=in_request,
            )
            # Judged before any check is made: an alert's refusal, below, is another thing.
            try:
                made = await CheckCoreService.bulk_create_checks(
                    db, UUID(str(params["agent_id"])), requests, vetted
                )
            except AgentNotFoundException as e:
                record_exception_in_span(e)
                raise NothingCreatedException("The agent no longer exists") from e
            except ValidationException as e:
                record_exception_in_span(e)
                raise NothingCreatedException(e.message) from e
        results |= dict(zip(entries, made.results, strict=True))
        alert_errors: list[str] = []
        check_ids = [r.check_id for r in made.results if r.check_id]
        if check_ids:
            await AlertCoreService.switch_off_for_checks(
                db,
                [UUID(a) for a in params.get("switched_off_alert_ids") or []],
                check_ids,
            )
            # An alert deleted since the job was queued is reported, not assigned.
            for alert_id in filter(None, params.get("alert_ids") or []):
                error = await _assign_alert(db, UUID(alert_id), check_ids)
                if error:
                    alert_errors.append(error)
        return {
            "success_count": made.succeeded,
            "failure_count": made.failed + len(refused),
            "errors": refused
            + [
                f"Entry {entry}: {result.error or 'not created'}"
                for entry, result in zip(entries, made.results, strict=True)
                if result.status == BulkCheckOutcome.FAILED
            ]
            + alert_errors,
            "results": dict(sorted(results.items())),
        }
