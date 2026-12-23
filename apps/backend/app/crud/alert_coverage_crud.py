"""
Alert coverage CRUD - what decides which checks an alert covers: its scope, the
per-check state of an alert-check pair, and the facts a filter reads.

A global alert needs no mapping row to cover a check: a row holds only what is
particular to the pair (switched off, snoozed, overrides).
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.enum_model import AlertTriggerType

# The triggers that fire on missing results: no result is evaluated for them.
SILENCE_TRIGGERS = (AlertTriggerType.NO_DATA, AlertTriggerType.AGENT_OFFLINE)


@dataclass(frozen=True, slots=True)
class CheckFacts:
    """What an alert's `check_filters` read of a check."""

    id: UUID
    agent_id: UUID
    check_type: str
    display_name: str
    tags: list[str] | None


class AlertCoverageCRUD:
    """Database queries for which checks an alert covers."""

    @staticmethod
    async def enabled_alerts_on_check(
        db: AsyncSession, check_id: UUID
    ) -> list[tuple[Alert, datetime | None]]:
        """The enabled alerts mapped to the check, and every enabled global one
        not switched off for it, each with its pair's `held_since`. A global
        alert's filters are the caller's to apply. One statement."""
        result = await db.execute(
            select(Alert, AlertCheckMapping.held_since)
            .outerjoin(
                AlertCheckMapping,
                and_(
                    AlertCheckMapping.alert_id == Alert.id,
                    AlertCheckMapping.check_id == check_id,
                ),
            )
            .where(
                Alert.is_enabled.is_(True),
                or_(
                    AlertCheckMapping.is_enabled.is_(True),
                    and_(Alert.is_global.is_(True), AlertCheckMapping.id.is_(None)),
                ),
            )
            .options(selectinload(Alert.notification_mappings))
        )
        return [(alert, held_since) for alert, held_since in result.all()]

    @staticmethod
    async def checks_with_own_result_alerts(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> set[UUID]:
        """Which of `check_ids` an enabled non-global alert evaluates results
        for."""
        if not check_ids:
            return set()
        result = await db.execute(
            select(AlertCheckMapping.check_id)
            .join(Alert, Alert.id == AlertCheckMapping.alert_id)
            .where(
                AlertCheckMapping.check_id.in_(list(check_ids)),
                AlertCheckMapping.is_enabled.is_(True),
                Alert.is_enabled.is_(True),
                Alert.is_global.is_(False),
                Alert.trigger_type.not_in(SILENCE_TRIGGERS),
            )
            .distinct()
        )
        return set(result.scalars().all())

    @staticmethod
    async def global_result_alerts(
        db: AsyncSession,
    ) -> list[tuple[UUID, dict[str, Any]]]:
        """Each enabled global alert that evaluates results: its id and
        trigger_config."""
        result = await db.execute(
            select(Alert.id, Alert.trigger_config).where(
                Alert.is_global.is_(True),
                Alert.is_enabled.is_(True),
                Alert.trigger_type.not_in(SILENCE_TRIGGERS),
            )
        )
        return [(alert_id, config) for alert_id, config in result.all()]

    @staticmethod
    async def switched_off_pairs(
        db: AsyncSession,
        alert_ids: Collection[UUID],
        check_ids: Collection[UUID] | None = None,
    ) -> set[tuple[UUID, UUID]]:
        """The (alert, check) pairs of these alerts switched off, of
        `check_ids` when given."""
        if not alert_ids or (check_ids is not None and not check_ids):
            return set()
        query = select(AlertCheckMapping.alert_id, AlertCheckMapping.check_id).where(
            AlertCheckMapping.alert_id.in_(list(alert_ids)),
            AlertCheckMapping.is_enabled.is_(False),
        )
        if check_ids is not None:
            query = query.where(AlertCheckMapping.check_id.in_(list(check_ids)))
        result = await db.execute(query)
        return {(alert_id, check_id) for alert_id, check_id in result.all()}

    @staticmethod
    async def check_facts(
        db: AsyncSession, check_ids: Collection[UUID] | None = None
    ) -> list[CheckFacts]:
        """What a filter reads of each of `check_ids` (every check by default),
        in id order; a deleted one is left out."""
        query = select(
            Check.id, Check.agent_id, Check.check_type, Check.display_name, Check.tags
        ).order_by(Check.id)
        if check_ids is not None:
            query = query.where(Check.id.in_(list(check_ids)))
        result = await db.execute(query)
        return [CheckFacts(*row) for row in result.all()]

    @staticmethod
    async def list_global_alert_ids(db: AsyncSession) -> set[UUID]:
        """Every global alert, enabled or not (deleted ones excluded)."""
        result = await db.execute(select(Alert.id).where(Alert.is_global.is_(True)))
        return set(result.scalars().all())

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def switch_off(
        db: AsyncSession, alert_ids: Collection[UUID], check_id: UUID
    ) -> None:
        """Switch these alerts off for the check, whether or not the pair has a
        row; a snooze on it ends, since there is nothing left to hold back."""
        if not alert_ids:
            return
        await db.execute(
            pg_insert(AlertCheckMapping)
            .values(
                [
                    {"alert_id": alert_id, "check_id": check_id, "is_enabled": False}
                    for alert_id in sorted(alert_ids)
                ]
            )
            .on_conflict_do_update(
                constraint="uq_alert_check",
                set_={
                    "is_enabled": False,
                    "snoozed_until": None,
                    "updated_at": func.now(),
                },
            )
        )

    @staticmethod
    async def switch_on(
        db: AsyncSession, alert_ids: Collection[UUID], check_ids: Collection[UUID]
    ) -> None:
        """Switch these pairs back on where one is off; a pair with no row is
        left without one."""
        if not alert_ids or not check_ids:
            return
        await db.execute(
            update(AlertCheckMapping)
            .where(
                AlertCheckMapping.alert_id.in_(list(alert_ids)),
                AlertCheckMapping.check_id.in_(list(check_ids)),
                AlertCheckMapping.is_enabled.is_(False),
            )
            .values(is_enabled=True)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def ensure_pair(db: AsyncSession, alert_id: UUID, check_id: UUID) -> None:
        """Give the pair a row, to hold its state; one it has is left as it is."""
        await db.execute(
            pg_insert(AlertCheckMapping)
            .values(alert_id=alert_id, check_id=check_id, is_enabled=True)
            .on_conflict_do_nothing(constraint="uq_alert_check")
        )

    @staticmethod
    async def end_hold(db: AsyncSession, alert_id: UUID, check_id: UUID) -> None:
        """Clear the pair's `held_since`: the outage it held back is over."""
        await db.execute(
            update(AlertCheckMapping)
            .where(
                AlertCheckMapping.alert_id == alert_id,
                AlertCheckMapping.check_id == check_id,
            )
            .values(held_since=None)
            .execution_options(synchronize_session=False)
        )


def mapped_pairs(
    mappings: Sequence[AlertCheckMapping],
) -> dict[UUID, AlertCheckMapping]:
    """An alert's loaded mapping rows, by check."""
    return {mapping.check_id: mapping for mapping in mappings}
