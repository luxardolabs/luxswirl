"""
Alert hold - an outage a global alert does not tell of: the check was already
down when the alert came to cover it.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base


class AlertHold(Base):
    """One alert-check pair held back for the outage it was in at the upgrade.

    A status or latency alert's `held_since` follows that outage from result to
    result, and the hold is deleted once it is over, so the next one is told of
    (`AlertHoldCoreService`). A silence alert's stays as it is: it passes over a
    silence that began before `held_since` and tells of a later one. Any hold is
    deleted when the alert stops watching the check.
    """

    __tablename__ = "alert_holds"
    __table_args__ = (Index("idx_alert_holds_check", "check_id"),)

    alert_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("alerts.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The global alert",
    )

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The check held back",
    )

    held_since: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="The held outage's newest result known; a silence alert's: when the "
        "alert came to cover the check",
    )
