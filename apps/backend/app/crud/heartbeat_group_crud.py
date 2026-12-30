"""
Heartbeat group CRUD - database queries for groups, their keys and their heartbeats.
"""

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    CheckBusyException,
    DuplicateResourceException,
    HeartbeatBusyException,
)
from app.crud._request_wait import refused_past_request_wait
from app.crud.heartbeat_activity_crud import is_late
from app.models.check_model import Check
from app.models.enum_model import CheckType
from app.models.heartbeat_group_model import HeartbeatGroup, HeartbeatGroupMember
from app.models.heartbeat_model import Heartbeat

# The most new heartbeats one pass tells of; the next takes the rest.
_MOST_UNTOLD = 1_000


class MemberRow(NamedTuple):
    """A heartbeat of a group, and how it stands."""

    member: HeartbeatGroupMember
    display_name: str
    enabled: bool
    last_success: bool | None
    last_call_at: datetime | None
    late: bool


class HeartbeatGroupCRUD:
    """Database queries for heartbeat groups."""

    @staticmethod
    async def save(db: AsyncSession, group: HeartbeatGroup) -> None:
        """Store a new group, or the changed fields of one; the row with what the
        database set reloaded.

        Raises:
            DuplicateResourceException: Another has its name.
        """
        name = group.name
        try:
            async with db.begin_nested():
                db.add(group)
                await db.flush()
        except IntegrityError:
            raise DuplicateResourceException(
                f"There is a heartbeat group named {name} already"
            ) from None
        await db.refresh(group)

    @staticmethod
    async def delete(db: AsyncSession, group: HeartbeatGroup) -> None:
        """Delete the group; the database takes its heartbeats out of it."""
        await db.delete(group)
        await db.flush()

    @staticmethod
    async def get(db: AsyncSession, group_id: UUID) -> HeartbeatGroup | None:
        return await db.get(HeartbeatGroup, group_id)

    @staticmethod
    async def list_page(
        db: AsyncSession, *, skip: int, limit: int
    ) -> tuple[Sequence[HeartbeatGroup], int]:
        """A page of groups by name, and how many there are."""
        total = await db.scalar(select(func.count()).select_from(HeartbeatGroup))
        rows = await db.scalars(
            select(HeartbeatGroup)
            .order_by(HeartbeatGroup.name)
            .offset(skip)
            .limit(limit)
        )
        return rows.all(), total or 0

    @staticmethod
    async def counts(db: AsyncSession, group_ids: Collection[UUID]) -> dict[UUID, int]:
        """How many heartbeats each of these groups holds; one with none is left out."""
        if not group_ids:
            return {}
        rows = await db.execute(
            select(HeartbeatGroupMember.group_id, func.count())
            .where(HeartbeatGroupMember.group_id.in_(group_ids))
            .group_by(HeartbeatGroupMember.group_id)
        )
        return dict(rows.all())

    @staticmethod
    async def members(db: AsyncSession, group_id: UUID) -> list[MemberRow]:
        """The group's heartbeats by the name they are called."""
        # unbounded-reads: at most a group's max_heartbeats, 1,000
        rows = await db.execute(
            select(
                HeartbeatGroupMember,
                Check.display_name,
                Check.enabled,
                Heartbeat.last_success,
                Heartbeat.last_call_at,
                is_late(utc_now()),
            )
            .join(Heartbeat, Heartbeat.check_id == HeartbeatGroupMember.check_id)
            .join(Check, Check.id == HeartbeatGroupMember.check_id)
            .where(HeartbeatGroupMember.group_id == group_id)
            .order_by(HeartbeatGroupMember.called_as)
        )
        return [MemberRow(*row) for row in rows]

    @staticmethod
    async def group_of(
        db: AsyncSession, check_id: UUID
    ) -> tuple[HeartbeatGroup, str] | None:
        """The group a heartbeat is in, and the name it is called by there."""
        row = (
            await db.execute(
                select(HeartbeatGroup, HeartbeatGroupMember.called_as)
                .join(
                    HeartbeatGroupMember,
                    HeartbeatGroupMember.group_id == HeartbeatGroup.id,
                )
                .where(HeartbeatGroupMember.check_id == check_id)
            )
        ).first()
        return (row[0], row[1]) if row is not None else None

    @staticmethod
    async def parents_there(db: AsyncSession, check_ids: Collection[UUID]) -> set[UUID]:
        """Those of `check_ids` a heartbeat can depend on: stored still, and no
        heartbeat themselves."""
        if not check_ids:
            return set()
        rows = await db.scalars(
            select(Check.id).where(
                Check.id.in_(check_ids), Check.check_type != CheckType.HEARTBEAT
            )
        )
        return set(rows.all())

    # ── Holding one ──────────────────────────────────────────────────────────

    @staticmethod
    async def hold_to_change(db: AsyncSession, group_id: UUID) -> HeartbeatGroup | None:
        """The group as stored now, held until the transaction ends: once a change of
        its key is committed, no call that the old one let in is still to be taken.

        Raises:
            CheckBusyException: Calls held it for longer than a request waits.
        """
        async with refused_past_request_wait(db, CheckBusyException):
            return await db.scalar(
                select(HeartbeatGroup)
                .where(HeartbeatGroup.id == group_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )

    @staticmethod
    async def is_key(db: AsyncSession, key_hash: str) -> bool:
        """Whether a digest is that of a group's key."""
        found = await db.scalar(
            select(HeartbeatGroup.id).where(HeartbeatGroup.key_hash == key_hash)
        )
        return found is not None

    @staticmethod
    async def hold_by_key(db: AsyncSession, key_hash: str) -> HeartbeatGroup | None:
        """The group whose key has this digest, held as calls hold it: together, and
        never while its key is changed.

        Raises:
            HeartbeatBusyException: A change of it took longer than a request waits.
        """
        async with refused_past_request_wait(db, HeartbeatBusyException):
            return await db.scalar(
                select(HeartbeatGroup)
                .where(HeartbeatGroup.key_hash == key_hash)
                .with_for_update(key_share=True, read=True)
                .execution_options(populate_existing=True)
            )

    @staticmethod
    async def hold_to_make(db: AsyncSession, group_id: UUID) -> None:
        """Hold the group, held by its key already, as the one call that makes a
        heartbeat in it: another waits, and then finds what this one made.

        Raises:
            HeartbeatBusyException: Others took longer than a request waits.
        """
        async with refused_past_request_wait(db, HeartbeatBusyException):
            await db.execute(
                select(HeartbeatGroup.id)
                .where(HeartbeatGroup.id == group_id)
                .with_for_update(key_share=True)
            )

    # ── Its heartbeats ───────────────────────────────────────────────────────

    @staticmethod
    async def called(db: AsyncSession, group_id: UUID, name: str) -> Heartbeat | None:
        """The group's heartbeat called by this name."""
        return await db.scalar(
            select(Heartbeat)
            .join(
                HeartbeatGroupMember,
                HeartbeatGroupMember.check_id == Heartbeat.check_id,
            )
            .where(
                HeartbeatGroupMember.group_id == group_id,
                HeartbeatGroupMember.called_as == name,
            )
        )

    @staticmethod
    async def add_member(db: AsyncSession, member: HeartbeatGroupMember) -> None:
        db.add(member)
        await db.flush()

    @staticmethod
    async def take_untold(
        db: AsyncSession, now: datetime
    ) -> dict[tuple[UUID, str], list[str]]:
        """Mark the heartbeats made since the last pass as told of, and read them: the
        names of each group's, by the group's id and name."""
        untold = (
            select(HeartbeatGroupMember.check_id)
            .where(HeartbeatGroupMember.told_at.is_(None))
            .order_by(HeartbeatGroupMember.made_at)
            .limit(_MOST_UNTOLD)
            .with_for_update(skip_locked=True)
        )
        rows = await db.execute(
            update(HeartbeatGroupMember)
            .where(
                HeartbeatGroupMember.check_id.in_(untold),
                HeartbeatGroupMember.group_id == HeartbeatGroup.id,
            )
            .values(told_at=now)
            .returning(
                HeartbeatGroup.id, HeartbeatGroup.name, HeartbeatGroupMember.called_as
            )
            .execution_options(synchronize_session=False)
        )
        found: dict[tuple[UUID, str], list[str]] = {}
        for group_id, group_name, called_as in rows:
            found.setdefault((group_id, group_name), []).append(called_as)
        return {group: sorted(names) for group, names in found.items()}
