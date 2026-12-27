"""
Outside watch model - the address LuxSwirl calls to say that it is alive.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.encrypted_types import EncryptedString
from app.models.base_model import Base, TimestampMixin

# The one row there is.
OUTSIDE_WATCH_ID = UUID("00000000-0000-4000-8000-0000000000a1")


class OutsideWatch(TimestampMixin, Base):
    """
    The one address, outside this server, that is told it is alive.

    What watches there says so when the calls stop: the server is down, or it cannot
    tell anybody of anything (`AliveCallCoreService`). The address is a credential:
    whoever has it can say that a dead server lives.
    """

    __tablename__ = "outside_watches"

    id: Mapped[UUID] = mapped_column(
        Uuid,
        primary_key=True,
        default=OUTSIDE_WATCH_ID,
        comment="The same for every install: there is one row at most",
    )

    url: Mapped[str] = mapped_column(
        EncryptedString(8192),
        nullable=False,
        comment="The address called, encrypted at rest",
    )

    interval_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="How often it is called"
    )

    is_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
        comment="Whether it is called",
    )

    last_called_at: Mapped[datetime | None] = mapped_column(
        nullable=True, comment="When it was last called, answered or not"
    )

    last_answered_at: Mapped[datetime | None] = mapped_column(
        nullable=True, comment="When it last took a call"
    )

    last_error: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="Why the last call failed (NULL = it did not)",
    )

    held_back: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
        comment="Why it is not called now: what is wrong with alerting (NULL = nothing)",
    )

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return f"<OutsideWatch(enabled={self.is_enabled})>"
