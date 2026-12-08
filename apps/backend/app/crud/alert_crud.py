"""
Alert CRUD - database queries for alerts, alert mappings, and notification logs.
"""

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import (
    and_,
    case,
    delete,
    func,
    literal,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, lazyload, selectinload

from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.alert_notification_mapping_model import AlertNotificationMapping
from app.models.check_result_model import CheckResult
from app.models.enum_model import AlertTriggerType, NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider

# Every status a notification row can hold: a row records a decision the
# alert evaluation made for this state, whether it is still awaiting delivery
# (pending, sending, retrying) or its delivery ended (sent, failed, rate
# limited, suppressed). `get_last_notification_for_dedup` reads them all:
# counting only `sent` would forget the state each time delivery failed, and
# leaving out the undelivered would decide one state twice before its first
# notification was delivered.
DEDUP_RELEVANT_STATUSES = tuple(status.value for status in NotificationStatus)


class AlertCRUD:
    """Database queries for alerts and their relationships."""

    @staticmethod
    async def get_by_id(
        db: AsyncSession,
        alert_id: UUID,
        *,
        include_deleted: bool = False,
        with_mappings: bool = False,
    ) -> Alert | None:
        query = select(Alert).where(Alert.id == alert_id)
        if include_deleted:
            query = query.execution_options(include_deleted=True)
        if with_mappings:
            query = query.options(
                selectinload(Alert.notification_mappings),
                selectinload(Alert.check_mappings),
            )
        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def lock(db: AsyncSession, alert_id: UUID) -> None:
        """Hold `alert_id`'s row until the transaction ends, so a second
        replacement of its checks waits for this one. FOR NO KEY UPDATE: a
        mapping inserted meanwhile takes only a key-share lock on the alert
        for its foreign key, and is not made to wait."""
        await db.execute(
            select(Alert.id)
            .where(Alert.id == alert_id)
            # key_share on a write lock is PostgreSQL's FOR NO KEY UPDATE.
            .with_for_update(key_share=True)
        )

    @staticmethod
    async def count_enabled(db: AsyncSession) -> int:
        """Count alert rules where is_enabled is True (excluding soft-deleted)."""
        result = await db.execute(
            select(func.count(Alert.id)).where(Alert.is_enabled.is_(True))
        )
        return result.scalar() or 0

    @staticmethod
    async def list_paginated(
        db: AsyncSession,
        *,
        skip: int = 0,
        limit: int = 100,
        is_enabled: bool | None = None,
        is_global: bool | None = None,
        include_deleted: bool = False,
    ) -> tuple[Sequence[Alert], int]:
        """Paginated list of alerts with notification_mappings loaded."""
        query = select(Alert)
        if include_deleted:
            query = query.execution_options(include_deleted=True)
        if is_enabled is not None:
            query = query.where(Alert.is_enabled == is_enabled)
        if is_global is not None:
            query = query.where(Alert.is_global == is_global)

        total = (
            await db.scalar(select(func.count()).select_from(query.subquery()))
        ) or 0

        result = await db.execute(
            query.options(
                selectinload(Alert.notification_mappings),
                selectinload(Alert.check_mappings),
            )
            .order_by(Alert.id)
            .offset(skip)
            .limit(limit)
        )
        return result.scalars().all(), total

    @staticmethod
    async def list_mapped_alert_ids_for_check(
        db: AsyncSession, check_id: UUID
    ) -> set[UUID]:
        """Alert ids already mapped to this check, in one round-trip.

        Args:
            db: Database session.
            check_id: The check to look up.

        Returns:
            The set of alert ids that already have a mapping row.
        """
        result = await db.execute(
            select(AlertCheckMapping.alert_id).where(
                AlertCheckMapping.check_id == check_id
            )
        )
        return set(result.scalars())

    @staticmethod
    async def get_check_mapping(
        db: AsyncSession, alert_id: UUID, check_id: UUID
    ) -> AlertCheckMapping | None:
        """The alert-check pair, or None. The join to Alert finds no pair of a
        deleted alert (the session hides deleted alerts): such a pair is gone."""
        result = await db.execute(
            select(AlertCheckMapping)
            .join(Alert, Alert.id == AlertCheckMapping.alert_id)
            .where(
                and_(
                    AlertCheckMapping.alert_id == alert_id,
                    AlertCheckMapping.check_id == check_id,
                )
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def delete_check_mapping(
        db: AsyncSession, alert_id: UUID, check_id: UUID
    ) -> int:
        """Delete one alert-check mapping; how many rows went (0 or 1).

        Counts the ids DELETE ... RETURNING hands back: typed, unlike `rowcount`.
        """
        result = await db.execute(
            delete(AlertCheckMapping)
            .where(
                and_(
                    AlertCheckMapping.alert_id == alert_id,
                    AlertCheckMapping.check_id == check_id,
                )
            )
            .returning(AlertCheckMapping.id)
        )
        return len(result.scalars().all())

    @staticmethod
    async def list_check_mappings(
        db: AsyncSession, check_id: UUID
    ) -> Sequence[AlertCheckMapping]:
        """Every alert mapping of one check, with its per-mapping state."""
        result = await db.execute(
            select(AlertCheckMapping).where(AlertCheckMapping.check_id == check_id)
        )
        return result.scalars().all()

    @staticmethod
    async def list_alert_ids_for_check(db: AsyncSession, check_id: UUID) -> list[UUID]:
        """All alert ids assigned to a check (regardless of enabled state)."""
        result = await db.execute(
            select(AlertCheckMapping.alert_id).where(
                AlertCheckMapping.check_id == check_id
            )
        )
        return [row[0] for row in result.fetchall()]

    @staticmethod
    async def list_alert_ids_for_checks(
        db: AsyncSession, check_ids: Sequence[UUID]
    ) -> dict[UUID, set[UUID]]:
        """Alert ids per check, in one round-trip.

        The bulk-assign path needs every target check's current assignments
        before it can append to them; asking per check costs one query per
        check in the selection.

        Returns:
            check_id -> its alert ids, omitting checks with none.
        """
        if not check_ids:
            return {}
        result = await db.execute(
            select(AlertCheckMapping.check_id, AlertCheckMapping.alert_id).where(
                AlertCheckMapping.check_id.in_(check_ids)
            )
        )
        by_check: dict[UUID, set[UUID]] = {}
        for check_id, alert_id in result:
            by_check.setdefault(check_id, set()).add(alert_id)
        return by_check

    @staticmethod
    async def list_global_enabled_alert_ids(db: AsyncSession) -> list[UUID]:
        """Ids of all enabled, non-deleted, global alerts."""
        result = await db.execute(
            select(Alert.id).where(
                and_(
                    Alert.is_global.is_(True),
                    Alert.is_enabled.is_(True),
                )
            )
        )
        return [row[0] for row in result.fetchall()]

    @staticmethod
    async def list_active_alerts_for_check(
        db: AsyncSession, check_id: UUID
    ) -> Sequence[Alert]:
        """Enabled, non-deleted alerts mapped to a check, with notification_mappings loaded."""
        result = await db.execute(
            select(Alert)
            .join(AlertCheckMapping)
            .where(
                and_(
                    AlertCheckMapping.check_id == check_id,
                    AlertCheckMapping.is_enabled.is_(True),
                    Alert.is_enabled.is_(True),
                )
            )
            .options(selectinload(Alert.notification_mappings))
        )
        return result.scalars().all()

    @staticmethod
    async def get_recent_results_for_check(
        db: AsyncSession,
        check_id: UUID,
        limit: int,
        *,
        at_or_before: datetime | None = None,
        agent_id: UUID | None = None,
    ) -> Sequence[CheckResult]:
        """Most recent N results for a check, newest first; with `at_or_before`,
        the N up to that instant (the results a result is judged against), and
        with `agent_id`, that agent's alone."""
        query = select(CheckResult).where(CheckResult.check_id == check_id)
        if at_or_before is not None:
            query = query.where(CheckResult.timestamp <= at_or_before)
        if agent_id is not None:
            query = query.where(CheckResult.agent_id == agent_id)
        result = await db.execute(
            query.order_by(CheckResult.timestamp.desc()).limit(limit)
        )
        return result.scalars().all()

    @staticmethod
    async def latest_results_by_agent(
        db: AsyncSession,
        check_id: UUID,
        agent_ids: Collection[UUID],
        *,
        at_or_before: datetime,
        with_latency: bool = False,
    ) -> list[CheckResult]:
        """Each of `agent_ids`' newest result for the check up to
        `at_or_before` (with `with_latency`, its newest that has a latency); an
        agent that never reported it is left out. One statement, a backward
        index probe per agent, however many agents and however long one has
        been silent; the results' relations are not loaded."""
        if not agent_ids:
            return []
        conditions = [
            CheckResult.agent_id == Agent.id,
            CheckResult.check_id == check_id,
            CheckResult.timestamp <= at_or_before,
        ]
        if with_latency:
            conditions.append(CheckResult.latency_ms.is_not(None))
        newest = (
            select(CheckResult)
            .where(*conditions)
            .order_by(CheckResult.timestamp.desc())
            .limit(1)
            .lateral("newest_result")
        )
        latest = aliased(CheckResult, newest)
        result = await db.execute(
            select(latest)
            .select_from(Agent)
            .join(newest, true())
            .where(Agent.id.in_(list(agent_ids)))
            .options(lazyload("*"))
        )
        return list(result.scalars().all())

    @staticmethod
    async def checks_with_result_alerts(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> set[UUID]:
        """Which of `check_ids` an enabled alert evaluates results for (any
        trigger but the silence ones, which fire on missing results)."""
        if not check_ids:
            return set()
        result = await db.execute(
            select(AlertCheckMapping.check_id)
            .join(Alert, Alert.id == AlertCheckMapping.alert_id)
            .where(
                AlertCheckMapping.check_id.in_(list(check_ids)),
                AlertCheckMapping.is_enabled.is_(True),
                Alert.is_enabled.is_(True),
                Alert.trigger_type.not_in(
                    [AlertTriggerType.NO_DATA, AlertTriggerType.AGENT_OFFLINE]
                ),
            )
            .distinct()
        )
        return set(result.scalars().all())

    @staticmethod
    async def provider_enabled_on_alert(
        db: AsyncSession, alert_id: UUID, provider_id: UUID
    ) -> bool:
        """Whether the provider is mapped to the alert, its mapping enabled."""
        result = await db.execute(
            select(AlertNotificationMapping.id).where(
                AlertNotificationMapping.alert_id == alert_id,
                AlertNotificationMapping.notification_provider_id == provider_id,
                AlertNotificationMapping.is_enabled.is_(True),
            )
        )
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def list_active_notif_mappings_for_alert(
        db: AsyncSession, alert_id: UUID
    ) -> Sequence[AlertNotificationMapping]:
        """Enabled notification mappings for an alert whose provider is live
        (not soft-deleted), with the provider loaded. The join is what drops a
        deleted provider's mapping: the session hides deleted providers."""
        result = await db.execute(
            select(AlertNotificationMapping)
            .join(
                NotificationProvider,
                NotificationProvider.id
                == AlertNotificationMapping.notification_provider_id,
            )
            .where(
                and_(
                    AlertNotificationMapping.alert_id == alert_id,
                    AlertNotificationMapping.is_enabled.is_(True),
                )
            )
            .options(selectinload(AlertNotificationMapping.notification_provider))
        )
        return result.scalars().all()

    @staticmethod
    async def get_last_notification_for_dedup(
        db: AsyncSession,
        alert_id: UUID,
        check_id: UUID,
        *,
        skip_hashes: Collection[str] = (),
    ) -> NotificationLog | None:
        """Most recent dedup-relevant notification row for an alert+check pairing.

        Used by `_should_send_notification` to decide whether the current alert
        evaluation represents a new state. Reads every status
        (`DEDUP_RELEVANT_STATUSES`): a row awaiting delivery is as much a
        decision for its state as one delivered, and filtering to `sent` only
        would reset the dedup memory every time the provider was disabled /
        rate-limited / failed, producing one notification row per check
        execution. Rows decided in one instant are told apart by
        `decision_seq`.

        Uses the denormalized `notification_logs.check_id` column so the lookup is a
        single-table index scan — earlier versions joined through `check_results`,
        which on large datasets pushed sort buffers past PostgreSQL's shared memory.

        `skip_hashes` passes over rows in those states (a parent's outage over
        the check's own), to read the alert's last word on the check itself.
        """
        conditions = [
            NotificationLog.alert_id == alert_id,
            NotificationLog.check_id == check_id,
            NotificationLog.status.in_(DEDUP_RELEVANT_STATUSES),
        ]
        if skip_hashes:
            conditions.append(
                or_(
                    NotificationLog.notification_hash.is_(None),
                    NotificationLog.notification_hash.not_in(list(skip_hashes)),
                )
            )
        result = await db.execute(
            select(NotificationLog)
            .where(and_(*conditions))
            .order_by(
                NotificationLog.sent_at.desc(), NotificationLog.decision_seq.desc()
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def list_enabled_alerts_by_trigger(
        db: AsyncSession, trigger_types: Sequence[AlertTriggerType]
    ) -> Sequence[Alert]:
        """Enabled, non-deleted alerts of these trigger types, with their check
        mappings loaded."""
        result = await db.execute(
            select(Alert)
            .where(
                and_(
                    Alert.trigger_type.in_(trigger_types),
                    Alert.is_enabled.is_(True),
                )
            )
            .options(selectinload(Alert.check_mappings))
        )
        return result.scalars().all()

    @staticmethod
    async def last_notifications_by_subject(
        db: AsyncSession,
        alert_id: UUID,
        *,
        check_ids: Sequence[UUID] = (),
        agent_ids: Sequence[UUID] = (),
    ) -> dict[UUID, NotificationLog]:
        """The newest dedup-relevant notification row per check (or per agent)
        for one alert, in one round-trip: the bulk form of
        `get_last_notification_for_dedup`.

        Pass `check_ids` for a check alert or `agent_ids` for an agent alert;
        the result is keyed by that id.
        """
        subject = NotificationLog.agent_id if agent_ids else NotificationLog.check_id
        ids = agent_ids or check_ids
        if not ids:
            return {}
        ranked = (
            select(
                NotificationLog.id,
                func.row_number()
                .over(partition_by=subject, order_by=NotificationLog.sent_at.desc())
                .label("rn"),
            )
            .where(
                and_(
                    NotificationLog.alert_id == alert_id,
                    subject.in_(ids),
                    NotificationLog.status.in_(DEDUP_RELEVANT_STATUSES),
                )
            )
            .subquery()
        )
        result = await db.execute(
            select(NotificationLog).join(
                ranked, and_(ranked.c.id == NotificationLog.id, ranked.c.rn == 1)
            )
        )
        rows = result.scalars().all()
        if agent_ids:
            return {row.agent_id: row for row in rows if row.agent_id is not None}
        return {row.check_id: row for row in rows if row.check_id is not None}

    @staticmethod
    async def get_check_result_by_id(
        db: AsyncSession, check_result_id: UUID
    ) -> CheckResult | None:
        result = await db.execute(
            select(CheckResult).where(CheckResult.id == check_result_id).limit(1)
        )
        return result.scalar_one_or_none()

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_alert(
        db: AsyncSession,
        alert: Alert,
        provider_ids: Sequence[UUID],
        check_ids: Sequence[UUID],
    ) -> Alert:
        """Insert an alert with its provider and check mappings; the refreshed alert."""
        db.add(alert)
        await db.flush()  # the mappings need alert.id
        db.add_all(
            AlertNotificationMapping(
                alert_id=alert.id, notification_provider_id=provider_id, is_enabled=True
            )
            for provider_id in provider_ids
        )
        db.add_all(
            AlertCheckMapping(alert_id=alert.id, check_id=check_id, is_enabled=True)
            for check_id in check_ids
        )
        await db.flush()
        await db.refresh(alert)
        return alert

    @staticmethod
    async def save_alert(db: AsyncSession, alert: Alert) -> Alert:
        """Write an alert's changed fields; the refreshed alert."""
        await db.flush()
        await db.refresh(alert)
        return alert

    @staticmethod
    async def hard_delete_alert(db: AsyncSession, alert: Alert) -> None:
        """Delete an alert row (its mappings cascade)."""
        await db.delete(alert)

    @staticmethod
    async def list_provider_ids(db: AsyncSession, alert_id: UUID) -> list[UUID]:
        """The live providers `alert_id` notifies, in id order: a deleted
        provider's mapping notifies no one, so it is not one of them."""
        result = await db.execute(
            select(AlertNotificationMapping.notification_provider_id)
            .join(
                NotificationProvider,
                NotificationProvider.id
                == AlertNotificationMapping.notification_provider_id,
            )
            .where(
                AlertNotificationMapping.alert_id == alert_id,
            )
            .order_by(AlertNotificationMapping.notification_provider_id)
        )
        return list(result.scalars().all())

    @staticmethod
    async def list_mapped_provider_ids(db: AsyncSession, alert_id: UUID) -> list[UUID]:
        """Every provider `alert_id` has a mapping to, deleted ones included."""
        result = await db.execute(
            select(AlertNotificationMapping.notification_provider_id).where(
                AlertNotificationMapping.alert_id == alert_id
            )
        )
        return list(result.scalars().all())

    @staticmethod
    async def list_check_ids(db: AsyncSession, alert_id: UUID) -> list[UUID]:
        """The checks `alert_id` is mapped to, in id order."""
        result = await db.execute(
            select(AlertCheckMapping.check_id)
            .where(AlertCheckMapping.alert_id == alert_id)
            .order_by(AlertCheckMapping.check_id)
        )
        return list(result.scalars().all())

    @staticmethod
    async def replace_provider_mappings(
        db: AsyncSession, alert_id: UUID, provider_ids: Sequence[UUID]
    ) -> tuple[int, int]:
        """Make `provider_ids` exactly the alert's providers; (added, removed).

        A provider kept keeps its mapping row, and with it its enabled state.
        """
        current = set(await AlertCRUD.list_mapped_provider_ids(db, alert_id))
        wanted = set(provider_ids)
        removed = current - wanted
        if removed:
            await db.execute(
                delete(AlertNotificationMapping).where(
                    AlertNotificationMapping.alert_id == alert_id,
                    AlertNotificationMapping.notification_provider_id.in_(removed),
                )
            )
        added = wanted - current
        if added:
            # A concurrent replacement may insert the same pair first: one row stays.
            await db.execute(
                pg_insert(AlertNotificationMapping)
                .values(
                    [
                        {
                            "alert_id": alert_id,
                            "notification_provider_id": provider_id,
                            "is_enabled": True,
                        }
                        for provider_id in added
                    ]
                )
                .on_conflict_do_nothing(constraint="uq_alert_notification")
            )
        await db.flush()
        return len(added), len(removed)

    @staticmethod
    async def replace_check_mappings(
        db: AsyncSession,
        alert_id: UUID,
        current: Collection[UUID],
        check_ids: Sequence[UUID],
    ) -> tuple[int, int]:
        """Make `check_ids` the alert's checks, as a change from `current`,
        the list the caller read and judged; (added, removed).

        Only a check in `current` is removed: one mapped after that read was
        not judged, so it is left as it is. A check kept keeps its mapping
        row, and with it any snooze on it.
        """
        wanted = set(check_ids)
        removed = set(current) - wanted
        removed_count = 0
        if removed:
            # Counted from the rows deleted: one another session removed first
            # is not reported as removed here.
            deleted = await db.execute(
                delete(AlertCheckMapping)
                .where(
                    AlertCheckMapping.alert_id == alert_id,
                    AlertCheckMapping.check_id.in_(removed),
                )
                .returning(AlertCheckMapping.check_id)
            )
            removed_count = len(deleted.all())
        added = wanted - set(current)
        added_count = 0
        if added:
            # A concurrent attach may insert the same pair first: one row stays,
            # and only the rows inserted here are reported as added.
            inserted = await db.execute(
                pg_insert(AlertCheckMapping)
                .values(
                    [
                        {"alert_id": alert_id, "check_id": check_id, "is_enabled": True}
                        for check_id in added
                    ]
                )
                .on_conflict_do_nothing(constraint="uq_alert_check")
                .returning(AlertCheckMapping.check_id)
            )
            added_count = len(inserted.all())
        await db.flush()
        return added_count, removed_count

    @staticmethod
    async def add_check_mapping(
        db: AsyncSession, alert_id: UUID, check_id: UUID
    ) -> AlertCheckMapping:
        mapping = AlertCheckMapping(
            alert_id=alert_id, check_id=check_id, is_enabled=True
        )
        db.add(mapping)
        await db.flush()
        await db.refresh(mapping)
        return mapping

    @staticmethod
    async def add_check_mappings_for_alerts(
        db: AsyncSession, check_id: UUID, alert_ids: Sequence[UUID]
    ) -> None:
        """Map one check to several alerts."""
        db.add_all(
            AlertCheckMapping(alert_id=alert_id, check_id=check_id, is_enabled=True)
            for alert_id in alert_ids
        )
        await db.flush()

    @staticmethod
    async def snooze_check_mapping(
        db: AsyncSession,
        alert_id: UUID,
        check_id: UUID,
        *,
        now: datetime,
        extend_by: timedelta,
        latest: datetime,
    ) -> datetime | None:
        """Snooze the pair `extend_by` past its live snooze, or past `now`
        when it has none, and never past `latest`; the new snoozed_until, or
        None when the pair is not mapped.

        One UPDATE that reads and writes the row together: a detach committed
        meanwhile leaves no row to match, never a write the ORM finds missing.
        """
        current = AlertCheckMapping.snoozed_until
        start = case((current > now, current), else_=literal(now))
        result = await db.execute(
            update(AlertCheckMapping)
            .where(
                AlertCheckMapping.alert_id == alert_id,
                AlertCheckMapping.check_id == check_id,
            )
            .values(
                snoozed_until=func.least(
                    start + extend_by, literal(latest), type_=current.type
                )
            )
            .returning(AlertCheckMapping.snoozed_until)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def unsnooze_check_mapping(
        db: AsyncSession, alert_id: UUID, check_id: UUID
    ) -> bool:
        """Clear the pair's snooze; whether the pair is mapped. One UPDATE, so
        a detach committed meanwhile is a miss, not a stale write."""
        result = await db.execute(
            update(AlertCheckMapping)
            .where(
                AlertCheckMapping.alert_id == alert_id,
                AlertCheckMapping.check_id == check_id,
            )
            .values(snoozed_until=None)
            .returning(AlertCheckMapping.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def save_check_mapping(
        db: AsyncSession, mapping: AlertCheckMapping
    ) -> AlertCheckMapping:
        """Write a mapping's changed fields; the refreshed mapping."""
        await db.flush()
        await db.refresh(mapping)
        return mapping

    @staticmethod
    async def load_result_check_and_agent(
        db: AsyncSession, result: CheckResult
    ) -> None:
        """Load a check result's check and agent for alert evaluation."""
        await db.refresh(result, ["check", "agent"])

    @staticmethod
    async def add_notification_logs(
        db: AsyncSession, logs: Sequence[NotificationLog]
    ) -> None:
        db.add_all(logs)
        await db.flush()
