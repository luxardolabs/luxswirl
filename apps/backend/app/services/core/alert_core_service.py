"""
Alert service - business logic for alert configuration: alert CRUD, which checks
an alert watches, and snoozing an alert-check pair.

Evaluating check results against alerts and sending their notifications is
`alert_evaluation_core_service`.
"""

from collections.abc import Collection, Sequence
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import same_trigger
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    CheckBusyException,
    NotFoundException,
    TokenScopeException,
    ValidationException,
)
from app.core.synthetic_guard import SYNTHETIC, require_admin_actor
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.alert_coverage_crud import AlertCoverageCRUD
from app.crud.alert_crud import AlertCRUD
from app.crud.check_crud import CheckCRUD
from app.models.alert_model import Alert
from app.models.enum_model import AlertTriggerType
from app.schemas.alert_schema import (
    AlertCheckSnooze,
    AlertCreate,
    AlertOption,
    AlertResponse,
    AlertUpdate,
)
from app.schemas.alert_trigger_config_schema import normalized_trigger_config
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alert")

# PostgreSQL's lock_not_available: a NOWAIT lock another transaction holds.
_LOCK_NOT_AVAILABLE = "55P03"


# Alert columns that are never null: an update leaves them when sent empty.
_REQUIRED_ALERT_FIELDS = frozenset(
    {
        "name",
        "trigger_type",
        "trigger_config",
        "is_enabled",
        "is_global",
        "notify_on_recovery",
    }
)

# The longest an alert-check pair stays snoozed, from now, however often it is
# snoozed again.
MAX_SNOOZE = timedelta(days=1)


class AlertCoreService:
    """Service for alert configuration operations."""

    @staticmethod
    @spanned(ids=("alert_id",))
    async def get_alert_by_id(
        db: AsyncSession,
        alert_id: UUID,
        include_deleted: bool = False,
    ) -> Alert:
        """
        Get alert by ID.

        Args:
            db: Database session
            alert_id: Alert database ID
            include_deleted: Whether to include soft-deleted alerts

        Returns:
            Alert instance

        Raises:
            NotFoundException: If alert not found, or about LuxSwirl itself
                (`PlatformAlertCoreService`)
        """
        alert = await AlertCRUD.get_by_id(db, alert_id, include_deleted=include_deleted)
        if not alert or alert.trigger_type == AlertTriggerType.PLATFORM_HEALTH:
            raise NotFoundException(f"Alert {alert_id} not found")
        return alert

    @staticmethod
    @spanned()
    async def list_alerts(
        db: AsyncSession,
        skip: int = 0,
        limit: int = 100,
        is_enabled: bool | None = None,
        is_global: bool | None = None,
        include_deleted: bool = False,
    ) -> tuple[Sequence[Alert], int]:
        """
        List alerts with pagination.

        Args:
            db: Database session
            skip: Number of records to skip
            limit: Maximum number of records to return
            is_enabled: Filter by enabled status
            is_global: Filter by global status
            include_deleted: Whether to include soft-deleted alerts

        Returns:
            Tuple of (alerts list, total count)
        """
        return await AlertCRUD.list_paginated(
            db,
            skip=skip,
            limit=limit,
            is_enabled=is_enabled,
            is_global=is_global,
            include_deleted=include_deleted,
        )

    @staticmethod
    def known_trigger_type(alert: Alert) -> AlertTriggerType:
        """The alert's trigger type.

        Raises:
            ValidationException: One this release does not know, stored by a
                later one: the alert decides nothing until it is upgraded.
        """
        if alert.trigger_type is None:
            raise ValidationException(
                f"Alert {alert.name} has a trigger type this version does not know"
            )
        return alert.trigger_type

    @staticmethod
    def _to_response(
        alert: Alert, covered: dict[UUID, list[UUID]], providers: dict[UUID, int]
    ) -> AlertResponse:
        """The API shape of an alert loaded with its check mappings; `covered`
        holds the checks each global one covers, `providers` how many each
        alert notifies."""
        return AlertResponse(
            id=alert.id,
            name=alert.name,
            description=alert.description,
            trigger_type=AlertCoreService.known_trigger_type(alert),
            trigger_config=alert.trigger_config,
            is_enabled=alert.is_enabled,
            is_global=alert.is_global,
            notify_on_recovery=alert.notify_on_recovery,
            resend_interval_minutes=alert.resend_interval_minutes,
            max_resends=alert.max_resends,
            custom_subject=alert.custom_subject,
            custom_message=alert.custom_message,
            notification_provider_count=providers.get(alert.id, 0),
            check_count=(
                len(covered[alert.id]) if alert.is_global else alert.check_count
            ),
            created_at=alert.created_at,
            updated_at=alert.updated_at,
            deleted_at=alert.deleted_at,
        )

    @staticmethod
    @spanned(ids=("alert_id",))
    async def get_alert_response(db: AsyncSession, alert_id: UUID) -> AlertResponse:
        """One alert in its API shape, with its provider and check counts.

        Raises:
            NotFoundException: If alert not found
        """
        alert = await AlertCRUD.get_by_id(db, alert_id, with_mappings=True)
        if alert is None or alert.trigger_type == AlertTriggerType.PLATFORM_HEALTH:
            raise NotFoundException(f"Alert {alert_id} not found")
        covered = await AlertCoverageCoreService.covered_by_global(db, [alert])
        providers = await AlertCRUD.provider_counts(db, [alert_id])
        return AlertCoreService._to_response(alert, covered, providers)

    @staticmethod
    @spanned(ids=("alert_id",))
    async def update_alert_response(
        db: AsyncSession, alert_id: UUID, data: AlertUpdate
    ) -> AlertResponse:
        """Update an alert and return it in its API shape.

        Raises:
            NotFoundException: If alert not found
            ValidationException: If the update is invalid
        """
        await AlertCoreService.update_alert(db, alert_id, data)
        return await AlertCoreService.get_alert_response(db, alert_id)

    @staticmethod
    @spanned()
    async def list_alert_responses(
        db: AsyncSession,
        *,
        skip: int,
        limit: int,
        is_enabled: bool | None = None,
        is_global: bool | None = None,
    ) -> tuple[list[AlertResponse], int]:
        """A window of alerts in their API shape, and the total that match."""
        alerts, total = await AlertCoreService.list_alerts(
            db, skip=skip, limit=limit, is_enabled=is_enabled, is_global=is_global
        )
        covered = await AlertCoverageCoreService.covered_by_global(db, alerts)
        providers = await AlertCRUD.provider_counts(db, [a.id for a in alerts])
        return [
            AlertCoreService._to_response(a, covered, providers) for a in alerts
        ], total

    @staticmethod
    @spanned()
    async def create_alert_response(
        db: AsyncSession, data: AlertCreate
    ) -> AlertResponse:
        """Create an alert and return it in its API shape, counts included.

        Raises:
            ValidationException: If the alert is invalid
            DuplicateResourceException: If an alert with that name exists
        """
        alert = await AlertCoreService.create_alert(db, data)
        return await AlertCoreService.get_alert_response(db, alert.id)

    @staticmethod
    @spanned()
    async def require_providers(db: AsyncSession, provider_ids: list[UUID]) -> None:
        """Every notification provider exists.

        Raises:
            ValidationException: A provider id names no provider.
        """
        found = await NotificationCoreService.existing_provider_ids(db, provider_ids)
        missing = [p for p in dict.fromkeys(provider_ids) if p not in found]
        if missing:
            raise ValidationException(
                f"No notification provider has the id {missing[0]}"
            )

    @staticmethod
    def require_check_list(alert: Alert) -> None:
        """A non-global alert: only it is given a list of checks.

        Raises:
            ValidationException: The alert is global: it covers every check its
                filters match, not a list.
        """
        if alert.is_global:
            raise ValidationException(
                "A global alert covers every check its filters match; "
                "it takes no check list"
            )

    @staticmethod
    @spanned()
    async def require_checks(
        db: AsyncSession, check_ids: list[UUID], *, actor_is_admin: bool
    ) -> None:
        """Every check exists, and a synthetic one among them needs an admin:
        attaching an alert to it, or detaching one, changes how it is watched.

        The checks are held FOR SHARE until the caller's transaction ends, so
        none becomes synthetic between this judgement and the write it allows.
        One that another transaction is changing is not waited for.

        Raises:
            ValidationException: A check id names no check.
            AuthorizationException: A synthetic check, and the actor is not
                an admin.
            CheckBusyException: Another transaction is changing one of the
                checks; nothing was changed.
        """
        try:
            checks = await CheckCRUD.share_lock_checks(db, check_ids)
        except DBAPIError as exc:
            record_exception_in_span(exc)
            if _LOCK_NOT_AVAILABLE not in (
                getattr(exc.orig, "sqlstate", None),
                getattr(exc.orig, "pgcode", None),
            ):
                raise
            raise CheckBusyException() from exc
        found = {c.id for c in checks}
        missing = [c for c in dict.fromkeys(check_ids) if c not in found]
        if missing:
            raise ValidationException(f"No check has the id {missing[0]}")
        if any(c.check_type == SYNTHETIC for c in checks):
            require_admin_actor(actor_is_admin=actor_is_admin)

    @staticmethod
    @spanned()
    async def list_alert_options(db: AsyncSession) -> list[AlertOption]:
        """Every alert as a picker option."""
        alerts, _ = await AlertCoreService.list_alerts(db, limit=1000)
        options = [AlertOption.model_validate(alert) for alert in alerts]
        for option, alert in zip(options, alerts, strict=True):
            filters = AlertCoverageCoreService.filters(alert.trigger_config)
            if alert.is_global and filters is not None:
                option.filter_summary = filters.summary
        return options

    @staticmethod
    @spanned()
    async def count_alerts(db: AsyncSession) -> int:
        """How many alerts exist (soft-deleted excluded)."""
        _, total = await AlertCoreService.list_alerts(db, skip=0, limit=1)
        return total

    @staticmethod
    def _valid_trigger_config(
        trigger_type: AlertTriggerType, config: dict[str, Any]
    ) -> dict[str, Any]:
        """`config` held to its trigger type, in the form evaluation reads, by
        every path (the web form, the admin API, the MCP).

        Raises:
            ValidationException: It does not fit the trigger type.
        """
        try:
            return normalized_trigger_config(trigger_type, config)
        except ValueError as e:
            raise ValidationException(str(e)) from None

    @staticmethod
    @spanned()
    async def create_alert(
        db: AsyncSession,
        data: AlertCreate,
    ) -> Alert:
        """
        Create a new alert.

        Args:
            db: Database session
            data: Alert creation data

        Returns:
            Created alert

        Raises:
            ValidationException: Its trigger_config does not fit its trigger
                type, or it is global and names checks.
        """
        if data.is_global and data.check_ids:
            raise ValidationException(
                "A global alert covers every check its filters match; "
                "it takes no check_ids"
            )
        # Create alert
        alert = Alert(
            name=data.name,
            description=data.description,
            trigger_type=data.trigger_type,
            trigger_config=AlertCoreService._valid_trigger_config(
                data.trigger_type, data.trigger_config
            ),
            is_enabled=data.is_enabled,
            is_global=data.is_global,
            notify_on_recovery=data.notify_on_recovery,
            resend_interval_minutes=data.resend_interval_minutes,
            max_resends=data.max_resends,
            custom_subject=data.custom_subject,
            custom_message=data.custom_message,
        )

        # A global alert has no check to be mapped to: AlertCoverageCoreService
        # decides what it covers.
        alert = await AlertCRUD.add_alert(
            db,
            alert,
            provider_ids=data.notification_provider_ids,
            check_ids=data.check_ids,
        )

        logger.info(
            "Created alert",
            extra={"alert_name": alert.name, "alert_id": str(alert.id)},
        )

        return alert

    @staticmethod
    @spanned(ids=("alert_id",))
    async def update_alert(
        db: AsyncSession,
        alert_id: UUID,
        data: AlertUpdate,
    ) -> Alert:
        """
        Update an alert.

        Args:
            db: Database session
            alert_id: Alert ID
            data: Update data

        Returns:
            Updated alert

        Raises:
            NotFoundException: If alert not found
        """
        alert = await AlertCoreService.get_alert_by_id(db, alert_id)

        was_enabled, was_trigger = alert.is_enabled, alert.trigger_type

        # A field sent is written; a nullable one sent as null is cleared. A
        # required one sent as null is left as it is (a form leaves it empty).
        for field, value in data.model_dump(exclude_unset=True).items():
            if value is None and field in _REQUIRED_ALERT_FIELDS:
                continue
            setattr(alert, field, value)
        # Only a config sent, or read by another trigger, is held to the rules: a
        # stored one an older release took stays as it is.
        if data.trigger_type is not None or data.trigger_config is not None:
            alert.trigger_config = AlertCoreService._valid_trigger_config(
                AlertCoreService.known_trigger_type(alert), alert.trigger_config or {}
            )

        alert = await AlertCRUD.save_alert(db, alert)
        if not alert.is_enabled:
            # A disabled alert sees no outage end, so a hold kept through that
            # could hold back a later one.
            await AlertCoverageCRUD.end_hold(db, alert_id)
        elif not was_enabled or not same_trigger(was_trigger, alert.trigger_type):
            # As one switched on again: nothing watched for the end of what it told
            # of by the trigger it now has.
            await AlertEvaluationCoreService.start_afresh(db, alert)

        logger.info("Updated alert", extra={"alert_id": str(alert_id)})

        return alert

    @staticmethod
    @spanned(ids=("alert_id",))
    async def delete_alert(
        db: AsyncSession,
        alert_id: UUID,
        hard_delete: bool = False,
    ) -> None:
        """
        Delete an alert (soft delete by default).

        Args:
            db: Database session
            alert_id: Alert ID
            hard_delete: If True, permanently delete; if False, soft delete

        Raises:
            NotFoundException: If alert not found
        """
        alert = await AlertCoreService.get_alert_by_id(db, alert_id)

        if hard_delete:
            await AlertCRUD.hard_delete_alert(db, alert)
        else:
            alert.soft_delete()

        logger.info(
            "Deleted alert",
            extra={
                "alert_id": str(alert_id),
                "delete_kind": "hard" if hard_delete else "soft",
            },
        )

    @staticmethod
    @spanned(ids=("alert_id",))
    async def get_mapped_ids(
        db: AsyncSession, alert_id: UUID
    ) -> tuple[list[UUID], list[UUID]]:
        """The alert's (provider ids, check ids): of a global alert, the checks
        it covers."""
        alert = await AlertCoreService.get_alert_by_id(db, alert_id)
        covered = await AlertCoverageCoreService.covered_by_global(db, [alert])
        return (
            await AlertCRUD.list_provider_ids(db, alert_id),
            covered[alert_id]
            if alert.is_global
            else await AlertCRUD.list_check_ids(db, alert_id),
        )

    @staticmethod
    @spanned(ids=("alert_id",))
    async def set_providers(
        db: AsyncSession, alert_id: UUID, provider_ids: list[UUID]
    ) -> tuple[int, int]:
        """Make `provider_ids` exactly the alert's providers; (added, removed)."""
        await AlertCoreService.get_alert_by_id(db, alert_id)
        return await AlertCRUD.replace_provider_mappings(db, alert_id, provider_ids)

    @staticmethod
    @spanned(ids=("alert_id",))
    async def set_checks(
        db: AsyncSession,
        alert_id: UUID,
        check_ids: list[UUID],
        *,
        actor_is_admin: bool,
    ) -> tuple[int, int]:
        """Make `check_ids` exactly a non-global alert's checks; (added, removed).

        The alert is locked and its list read once: the checks gained and
        lost against that read are judged, and the write is that same change,
        so a check mapped after the read is neither judged nor removed. A
        check kept is not touched.

        Raises:
            NotFoundException: No such alert.
            ValidationException: The alert is global: it covers every check
                its filters match, not a list. Or a check id names no check.
            AuthorizationException: A synthetic check gained or lost, and the
                actor is not an admin.
        """
        await AlertCRUD.lock(db, alert_id)
        alert = await AlertCoreService.get_alert_by_id(db, alert_id)
        # Refused as global before the checks are judged.
        AlertCoreService.require_check_list(alert)
        current = set(await AlertCRUD.list_check_ids(db, alert_id))
        wanted = list(dict.fromkeys(check_ids))
        await AlertCoreService.require_checks(
            db, list(current ^ set(wanted)), actor_is_admin=actor_is_admin
        )
        changed = await AlertCRUD.replace_check_mappings(db, alert_id, current, wanted)
        if gained := set(wanted) - current:
            await AlertEvaluationCoreService.start_afresh(db, alert, gained)
        return changed

    @staticmethod
    @spanned(ids=("check_id", "alert_id"))
    async def add_check(
        db: AsyncSession,
        alert_id: UUID,
        check_id: UUID,
    ) -> UUID:
        """Add a check to an alert.

        Raises:
            NotFoundException: The alert is not there, or covers no check.
        """
        alert = await AlertCoreService.get_alert_by_id(db, alert_id)
        existing = await AlertCRUD.get_check_mapping(db, alert_id, check_id)

        if existing:
            raise ValidationException("Check already added to this alert")

        mapping = await AlertCRUD.add_check_mapping(db, alert_id, check_id)
        await AlertEvaluationCoreService.start_afresh(db, alert, [check_id])
        return mapping.id

    @staticmethod
    @spanned()
    async def copy_check_mappings(
        db: AsyncSession,
        source_check_id: UUID,
        target_check_id: UUID,
        *,
        may_assign_alerts: bool,
    ) -> None:
        """Map the target check to every alert of the source, state included.

        Each of the target's mappings takes the source mapping's `is_enabled`
        and `override_*` settings, so an alert the operator turned off for the
        source stays off for the copy, a global one included. That holds
        for a mapping the target already has, too. The snooze is not copied: it
        pauses notifications about the source's own current failure, which the
        new check does not share, and carrying it over would silence the new
        check's first failures. A global alert's pair with nothing particular to
        it is not copied: the alert covers the target as it covers any check.

        Raises:
            TokenScopeException: There is a mapping to copy, and the caller may
                not assign alerts.
        """
        sources = await AlertCRUD.list_mappings_to_copy(db, source_check_id)
        if sources and not may_assign_alerts:
            raise TokenScopeException(
                "The check has alerts, which its copy would be assigned too: "
                "this API token's scopes do not grant alerts:write",
                "alerts:write",
            )
        held = {
            mapping.alert_id: mapping
            for mapping in await AlertCRUD.list_check_mappings(db, target_check_id)
        }
        for source in sources:
            mapping = held.get(source.alert_id) or await AlertCRUD.add_check_mapping(
                db, source.alert_id, target_check_id
            )
            mapping.is_enabled = source.is_enabled
            mapping.override_resend_interval = source.override_resend_interval
            mapping.override_max_resends = source.override_max_resends
            await AlertCRUD.save_check_mapping(db, mapping)

    @staticmethod
    @spanned(ids=("check_id", "alert_id"))
    async def remove_check(
        db: AsyncSession,
        alert_id: UUID,
        check_id: UUID,
    ) -> None:
        """Remove a check from an alert."""
        await AlertCRUD.delete_check_mapping(db, alert_id, check_id)

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_alert_ids_for_check(
        db: AsyncSession,
        check_id: UUID,
    ) -> set[UUID]:
        """The alerts ticked for a check: those assigned to it, and every global
        one not switched off for it (`AlertCoverageCoreService`)."""
        return await AlertCoverageCoreService.alert_ids_on_check(db, check_id)

    @staticmethod
    @spanned()
    async def get_alert_ids_for_new_check(db: AsyncSession) -> set[UUID]:
        """The alerts ticked for a check not made yet: every global one."""
        return await AlertCoverageCRUD.list_global_alert_ids(db)

    @staticmethod
    @spanned(ids=("check_id",))
    async def sync_check_alerts(
        db: AsyncSession,
        check_id: UUID,
        alert_ids: list[UUID],
        *,
        offered_global_ids: Collection[UUID] | None = None,
    ) -> None:
        """
        Sync alert assignments for a check.

        Removes check from alerts not in the list and adds to new alerts. A
        global alert covers the check without being assigned: one not in the
        list is switched off for it, and one in the list switched back on.

        Args:
            db: Database session
            check_id: Check UUID
            alert_ids: List of alert IDs to assign
            offered_global_ids: The global alerts the list was chosen from: one
                made since is not among them, and is left on. None for all.
        """
        # Get current assignments
        current_alert_ids = await AlertCoreService.get_alert_ids_for_check(db, check_id)
        new_alert_ids = set(alert_ids)

        # NOT best-effort, and no longer swallowed. Both loops used to log a
        # warning and carry on, so the form returned success while the check was
        # wired to a different set of alerts than the operator had just chosen.
        # On a monitoring product that means an outage produces no notification
        # and nothing anywhere says so. A failure here propagates, the
        # transaction rolls back, and the caller is told.
        #
        # Both loops work on a set DIFFERENCE, so `add_check`'s "Check already
        # added to this alert" cannot fire — every id here is genuinely new or
        # genuinely being removed.

        global_ids = await AlertCoverageCRUD.list_global_alert_ids(db)
        removed = current_alert_ids - new_alert_ids
        added = new_alert_ids - current_alert_ids
        unticked = removed & global_ids
        if offered_global_ids is not None:
            unticked &= set(offered_global_ids)
        await AlertCoverageCRUD.switch_off(db, unticked, [check_id])
        await AlertCoreService._switch_on(db, added & global_ids, [check_id])

        # Remove from alerts that are no longer selected
        for alert_id in removed - global_ids:
            await AlertCoreService.remove_check(db, alert_id, check_id)

        # Add to newly selected alerts
        for alert_id in added - global_ids:
            await AlertCoreService.add_check(db, alert_id, check_id)

    @staticmethod
    @spanned(ids=("alert_id",))
    async def bulk_assign_to_checks(
        db: AsyncSession,
        alert_id: UUID,
        check_ids: list[UUID],
    ) -> int:
        """
        Assign one alert to many checks (preserving each check's existing alerts).

        Validates the alert exists, then adds the alert to every check that does
        not have it. A global alert covers them already: it is switched back on
        for any it was switched off for.

        Args:
            db: Database session
            alert_id: Alert UUID
            check_ids: Checks to assign the alert to

        Returns:
            Number of checks the alert was assigned to.

        Raises:
            ValueError: If the alert does not exist.
        """
        alert = await AlertCoreService.get_alert_by_id(db, alert_id)
        if not alert:
            raise ValueError(f"Alert not found: {alert_id}")

        if alert.is_global:
            await AlertCoreService._switch_on(db, [alert_id], check_ids)
        else:
            # One query for the whole selection's current assignments; the
            # writes run per check, but the reads do not scale with it.
            assigned = await AlertCRUD.list_alert_ids_for_checks(db, check_ids)
            gained = [
                cid
                for cid in dict.fromkeys(check_ids)
                if alert_id not in assigned.get(cid, ())
            ]
            for cid in gained:
                await AlertCRUD.add_check_mapping(db, alert_id, cid)
            if gained:
                await AlertEvaluationCoreService.start_afresh(db, alert, gained)
        logger.info(
            "Assigned alert to checks",
            extra={"alert_id": str(alert_id), "check_count": len(check_ids)},
        )
        return len(check_ids)

    @staticmethod
    @spanned()
    async def bulk_clear_from_checks(
        db: AsyncSession,
        check_ids: list[UUID],
    ) -> int:
        """
        Clear all alerts from many checks. Commits once at the end.

        Args:
            db: Database session
            check_ids: Checks to clear alerts from

        Returns:
            Number of checks cleared.
        """
        for cid in check_ids:
            await AlertCoreService.sync_check_alerts(db, cid, [])
        logger.info(
            "Cleared alerts from checks",
            extra={"check_count": len(check_ids)},
        )
        return len(check_ids)

    @staticmethod
    @spanned()
    async def switch_off_for_checks(
        db: AsyncSession, alert_ids: Collection[UUID], check_ids: Collection[UUID]
    ) -> None:
        """Switch global alerts off for these checks alone; an id that names no
        global alert is passed over."""
        await AlertCoverageCRUD.switch_off(db, alert_ids, check_ids)

    @staticmethod
    @spanned()
    async def _switch_on(
        db: AsyncSession, alert_ids: Collection[UUID], check_ids: Collection[UUID]
    ) -> None:
        """Switch global alerts back on for these checks; each pair that was off
        starts afresh, one that was on is left as it is."""
        back_on: dict[UUID, list[UUID]] = {}
        for alert_id, check_id in await AlertCoverageCRUD.switch_on(
            db, alert_ids, check_ids
        ):
            back_on.setdefault(alert_id, []).append(check_id)
        for alert_id, checks in back_on.items():
            alert = await AlertCRUD.get_by_id(db, alert_id)
            if alert is not None:
                await AlertEvaluationCoreService.start_afresh(db, alert, checks)

    @staticmethod
    @spanned(ids=("check_id", "alert_id"))
    async def _give_global_pair_a_row(
        db: AsyncSession, alert_id: UUID, check_id: UUID
    ) -> None:
        """A global alert covers a check with no row: give the pair one, to hold a
        snooze. A check it does not cover is left without, so it is not found."""
        alert = await AlertCRUD.get_by_id(db, alert_id)
        if (
            alert is not None
            and alert.is_global
            and await AlertCoverageCoreService.covers(db, alert, check_id)
        ):
            await AlertCoverageCRUD.ensure_pair(db, alert_id, check_id)

    @staticmethod
    @spanned(ids=("check_id", "alert_id"))
    async def snooze_alert_check(
        db: AsyncSession, alert_id: UUID, check_id: UUID, minutes: int = 15
    ) -> AlertCheckSnooze:
        """
        Snooze an alert-check relationship - temporarily pause notifications for this specific pairing.

        Monitoring continues, data is collected, but notifications are paused for THIS
        specific alert-check combination. Other alerts watching the same check are unaffected.

        Each call adds the specified minutes to snoozed_until.
        If already snoozed, extends the snooze period.

        Args:
            db: Database session
            alert_id: UUID of alert
            check_id: UUID of check
            minutes: Minutes to add to snooze time (default: 15)

        Returns:
            The pair, with its new snoozed_until.

        Raises:
            NotFoundException: If the alert does not watch the check: no
                mapping, or switched off, by another request meanwhile included
        """
        now = utc_now()
        await AlertCoreService._give_global_pair_a_row(db, alert_id, check_id)
        # One UPDATE that reads the current snooze and writes the new one: a
        # pair detached meanwhile is not found, never a stale ORM write.
        # However often it is extended, a snooze ends within MAX_SNOOZE.
        new_snooze_time = await AlertCRUD.snooze_check_mapping(
            db,
            alert_id,
            check_id,
            now=now,
            extend_by=timedelta(minutes=minutes),
            latest=now + MAX_SNOOZE,
        )
        if new_snooze_time is None:
            raise NotFoundException(
                f"Alert-check mapping not found for alert {alert_id} and check {check_id}"
            )
        # The row is held by the UPDATE until commit, so it is still there.
        mapping = await AlertCRUD.get_check_mapping(db, alert_id, check_id)
        if mapping is None:
            raise NotFoundException(
                f"Alert-check mapping not found for alert {alert_id} and check {check_id}"
            )

        logger.info(
            "Alert-check mapping snoozed",
            extra={
                "snoozed_until": str(new_snooze_time),
                "alert_name": mapping.alert.name,
                "alert_id": str(mapping.alert.id),
                "check_name": mapping.check.display_name,
                "check_id": str(mapping.check.id),
            },
        )

        return AlertCheckSnooze(
            alert_id=mapping.alert.id,
            alert_name=mapping.alert.name,
            check_id=mapping.check.id,
            check_name=mapping.check.display_name,
            snoozed_until=new_snooze_time,
        )

    @staticmethod
    @spanned(ids=("check_id", "alert_id"))
    async def unsnooze_alert_check(
        db: AsyncSession, alert_id: UUID, check_id: UUID
    ) -> None:
        """
        Un-snooze an alert-check relationship - resume notifications immediately.

        Args:
            db: Database session
            alert_id: UUID of alert
            check_id: UUID of check

        Raises:
            NotFoundException: If alert-check mapping not found
        """
        await AlertCoreService._give_global_pair_a_row(db, alert_id, check_id)
        # One UPDATE: a pair detached meanwhile is not found, never a stale
        # ORM write.
        if not await AlertCRUD.unsnooze_check_mapping(db, alert_id, check_id):
            raise NotFoundException(
                f"Alert-check mapping not found for alert {alert_id} and check {check_id}"
            )
        # The row is held by the UPDATE until commit, so it is still there.
        mapping = await AlertCRUD.get_check_mapping(db, alert_id, check_id)
        if mapping is None:
            raise NotFoundException(
                f"Alert-check mapping not found for alert {alert_id} and check {check_id}"
            )

        logger.info(
            "Alert-check mapping un-snoozed (notifications resumed)",
            extra={
                "alert_name": mapping.alert.name,
                "alert_id": str(mapping.alert.id),
                "check_name": mapping.check.display_name,
                "check_id": str(mapping.check.id),
            },
        )

        return None
