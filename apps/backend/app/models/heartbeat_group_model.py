"""
Heartbeat group models - one key for the jobs of many machines, and the heartbeats it
calls, each by a name.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.encrypted_types import EncryptedString
from app.models.base_model import Base, TimestampMixin, UUIDPrimaryKeyMixin


class HeartbeatGroup(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """
    Heartbeat group model - a key, and what a heartbeat it makes starts out as.

    The key can call the group's heartbeats and make new ones, up to `max_heartbeats`,
    and nothing else. A group with no key (`key_hash` NULL) had it revoked: its
    heartbeats are still called at their own addresses.
    """

    __tablename__ = "heartbeat_groups"

    name: Mapped[str] = mapped_column(
        String(100), unique=True, nullable=False, comment="What the group is called"
    )

    description: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="What its jobs are"
    )

    key_hash: Mapped[str | None] = mapped_column(
        String(64),
        unique=True,
        nullable=True,
        comment="SHA-256 of the key in the address its jobs call (NULL = revoked)",
    )

    key: Mapped[str | None] = mapped_column(
        EncryptedString(1000),
        nullable=True,
        comment="The key itself, encrypted at rest, to show it again (NULL = revoked)",
    )

    key_set_at: Mapped[datetime] = mapped_column(
        nullable=False, comment="When the key was last made, replaced or revoked"
    )

    defaults: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        comment="The settings of a heartbeat the key makes, as HeartbeatGroupDefaults validated them",
    )

    max_heartbeats: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="How many heartbeats the group holds at most",
    )

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return f"<HeartbeatGroup(id={self.id}, name={self.name!r})>"


class HeartbeatGroupMember(Base):
    """
    Heartbeat group member - a heartbeat of a group, and the name its job calls.

    The name in the address is kept apart from the check's own, so that a heartbeat
    renamed on the page is still the one its job calls.
    """

    __tablename__ = "heartbeat_group_members"
    __table_args__ = (
        UniqueConstraint(
            "group_id", "called_as", name="uq_heartbeat_group_members_name"
        ),
    )

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("heartbeats.check_id", ondelete="CASCADE"),
        primary_key=True,
        comment="The heartbeat: one is in one group at most",
    )

    group_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("heartbeat_groups.id", ondelete="CASCADE"),
        nullable=False,
        comment="The group whose key calls it",
    )

    called_as: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="Its name in the address its job calls"
    )

    made_at: Mapped[datetime] = mapped_column(
        nullable=False, comment="When its first call made it"
    )

    made_from: Mapped[str | None] = mapped_column(
        String(45), nullable=True, comment="The address its first call came from"
    )

    told_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When the news that it was made went out, or there was nobody to tell (NULL = not yet)",
    )
