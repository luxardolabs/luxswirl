"""
Alert coverage CRUD - what decides which checks an alert covers: its scope, the
per-check state of an alert-check pair, the facts a filter reads, and the pairs
held back for an outage from before the alert covered them.

A global alert needs no mapping row to cover a check: a row holds only what is
particular to the pair (switched off, snoozed, overrides).
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    and_,
    delete,
    exists,
    false,
    func,
    literal,
    not_,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.core.latency_threshold import COMPARISONS
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_hold_model import AlertHold
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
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


@dataclass(frozen=True, slots=True)
class ResultSpan:
    """What a stretch of a check's results came to; no latency when none had one."""

    any_success: bool
    lowest_ms: float | None
    highest_ms: float | None


class AlertCoverageCRUD:
    """Database queries for which checks an alert covers."""

    @staticmethod
    async def enabled_alerts_on_check(
        db: AsyncSession, check_id: UUID
    ) -> list[tuple[Alert, datetime | None]]:
        """The enabled alerts mapped to the check, and every enabled global one
        not switched off for it, each with when its pair was held. A global
        alert's filters are the caller's to apply. One statement."""
        result = await db.execute(
            select(Alert, AlertHold.held_since)
            .outerjoin(
                AlertCheckMapping,
                and_(
                    AlertCheckMapping.alert_id == Alert.id,
                    AlertCheckMapping.check_id == check_id,
                ),
            )
            .outerjoin(
                AlertHold,
                and_(AlertHold.alert_id == Alert.id, AlertHold.check_id == check_id),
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

    @staticmethod
    async def held_checks(db: AsyncSession, alert_id: UUID) -> dict[UUID, datetime]:
        """The checks held back for the alert, each with since when."""
        result = await db.execute(
            select(AlertHold.check_id, AlertHold.held_since).where(
                AlertHold.alert_id == alert_id
            )
        )
        return dict(result.all())

    @staticmethod
    async def all_holds(db: AsyncSession) -> list[tuple[UUID, UUID]]:
        """Every (alert, check) pair held back."""
        result = await db.execute(select(AlertHold.alert_id, AlertHold.check_id))
        return [(alert_id, check_id) for alert_id, check_id in result.all()]

    @staticmethod
    async def enabled_global_alerts(
        db: AsyncSession, alert_ids: Collection[UUID]
    ) -> dict[UUID, dict[str, Any]]:
        """Which of `alert_ids` are enabled global alerts, each with its
        trigger_config."""
        result = await db.execute(
            select(Alert.id, Alert.trigger_config).where(
                Alert.id.in_(list(alert_ids)),
                Alert.is_global.is_(True),
                Alert.is_enabled.is_(True),
            )
        )
        return dict(result.all())

    @staticmethod
    async def results_between(
        db: AsyncSession,
        check_id: UUID,
        after: datetime,
        until: datetime,
        *,
        agent_id: UUID | None = None,
    ) -> ResultSpan:
        """What the check's results after `after`, up to `until`, came to;
        with `agent_id`, that agent's alone."""
        query = select(
            func.coalesce(func.bool_or(CheckResult.success), false()),
            func.min(CheckResult.latency_ms),
            func.max(CheckResult.latency_ms),
        ).where(
            CheckResult.check_id == check_id,
            CheckResult.timestamp > after,
            CheckResult.timestamp <= until,
        )
        if agent_id is not None:
            query = query.where(CheckResult.agent_id == agent_id)
        any_success, lowest, highest = (await db.execute(query)).one()
        return ResultSpan(any_success, lowest, highest)

    @staticmethod
    async def coverage_changed_at(
        db: AsyncSession, alert_id: UUID, check_id: UUID
    ) -> datetime | None:
        """When the alert, the check or their pair was last written: whatever
        brings a check under an alert, or takes it out, writes one of them."""
        return await db.scalar(
            select(
                func.greatest(
                    Alert.updated_at, Check.updated_at, AlertCheckMapping.updated_at
                )
            )
            .select_from(Alert)
            .join(Check, Check.id == check_id)
            .outerjoin(
                AlertCheckMapping,
                and_(
                    AlertCheckMapping.alert_id == Alert.id,
                    AlertCheckMapping.check_id == Check.id,
                ),
            )
            .where(Alert.id == alert_id)
        )

    @staticmethod
    async def was_fine_between(
        db: AsyncSession,
        check_id: UUID,
        agent_ids: Collection[UUID],
        after: datetime,
        until: datetime,
        *,
        threshold: tuple[str, float] | None = None,
    ) -> bool:
        """Whether, at some result after `after` and up to `until`, the newest
        result of every one of `agent_ids` was good: a success, or with
        `threshold` (operator, value) a latency on its safe side, a result with
        no latency passed over. An agent with no result by then says nothing."""
        ids = list(agent_ids)

        def bad(row: Any) -> ColumnElement[bool]:
            meets: ColumnElement[bool] = row.success.is_(False)
            if threshold is not None:
                operator, value = threshold
                meets = COMPARISONS[operator](row.latency_ms, value)
            return meets

        good = aliased(CheckResult)
        found = select(literal(1)).where(
            good.check_id == check_id,
            good.agent_id.in_(ids),
            good.timestamp > after,
            good.timestamp <= until,
            not_(bad(good)),
        )
        if threshold is not None:
            found = found.where(good.latency_ms.is_not(None))
        if len(ids) > 1:
            other = aliased(CheckResult)
            newest = select(other).where(
                other.agent_id == Agent.id,
                other.check_id == check_id,
                other.timestamp <= good.timestamp,
            )
            if threshold is not None:
                newest = newest.where(other.latency_ms.is_not(None))
            then = aliased(
                CheckResult,
                newest.order_by(other.timestamp.desc())
                .limit(1)
                .correlate(Agent, good)
                .lateral("newest_then"),
            )
            found = found.where(
                ~exists(
                    select(literal(1))
                    .select_from(Agent)
                    .join(then, true())
                    .where(Agent.id.in_(ids), bad(then))
                    .correlate(good)
                )
            )
        return bool(await db.scalar(select(exists(found))))

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def switch_off(
        db: AsyncSession, alert_ids: Collection[UUID], check_ids: Collection[UUID]
    ) -> None:
        """Switch these global alerts off for these checks, whether or not a pair
        has a row; a snooze or hold on it ends, since there is nothing left to
        hold back. An alert or check deleted meanwhile is passed over. Two
        statements, however many pairs."""
        if not alert_ids or not check_ids:
            return
        pairs = (
            select(func.gen_random_uuid(), Alert.id, Check.id, false())
            .join(Check, true())
            .where(
                Alert.id.in_(list(alert_ids)),
                Alert.is_global.is_(True),
                Check.id.in_(list(check_ids)),
            )
            .order_by(Alert.id, Check.id)
        )
        await db.execute(
            pg_insert(AlertCheckMapping)
            .from_select(
                ["id", "alert_id", "check_id", "is_enabled"],
                pairs,
                include_defaults=False,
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
        await db.execute(
            delete(AlertHold).where(
                AlertHold.alert_id.in_(list(alert_ids)),
                AlertHold.check_id.in_(list(check_ids)),
            )
        )

    @staticmethod
    async def switch_on(
        db: AsyncSession, alert_ids: Collection[UUID], check_ids: Collection[UUID]
    ) -> None:
        """Switch these pairs back on where one is off, with no snooze; a pair
        with no row is left without one."""
        if not alert_ids or not check_ids:
            return
        await db.execute(
            update(AlertCheckMapping)
            .where(
                AlertCheckMapping.alert_id.in_(list(alert_ids)),
                AlertCheckMapping.check_id.in_(list(check_ids)),
                AlertCheckMapping.is_enabled.is_(False),
            )
            .values(is_enabled=True, snoozed_until=None)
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
    async def end_hold(
        db: AsyncSession, alert_id: UUID, check_id: UUID | None = None
    ) -> None:
        """End the alert's hold on the check, or every hold of the alert."""
        statement = delete(AlertHold).where(AlertHold.alert_id == alert_id)
        if check_id is not None:
            statement = statement.where(AlertHold.check_id == check_id)
        await db.execute(statement)

    @staticmethod
    async def end_holds(db: AsyncSession, pairs: Collection[tuple[UUID, UUID]]) -> None:
        """End the holds on these (alert, check) pairs."""
        if pairs:
            await db.execute(
                delete(AlertHold).where(
                    tuple_(AlertHold.alert_id, AlertHold.check_id).in_(list(pairs))
                )
            )

    @staticmethod
    async def move_hold(
        db: AsyncSession, alert_id: UUID, check_id: UUID, held_since: datetime
    ) -> None:
        """Move the pair's hold to `held_since`."""
        await db.execute(
            update(AlertHold)
            .where(AlertHold.alert_id == alert_id, AlertHold.check_id == check_id)
            .values(held_since=func.greatest(AlertHold.held_since, held_since))
            .execution_options(synchronize_session=False)
        )


def mapped_pairs(
    mappings: Sequence[AlertCheckMapping],
) -> dict[UUID, AlertCheckMapping]:
    """An alert's loaded mapping rows, by check."""
    return {mapping.check_id: mapping for mapping in mappings}
