"""
Outage acknowledgement model - who said that they are on an outage, and when.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base, UUIDPrimaryKeyMixin


class OutageAcknowledgement(Base, UUIDPrimaryKeyMixin):
    """
    Somebody's word that they are on an outage.

    An outage is no row: it is worked out from a check's results each time it is read
    (`OutageCoreService`). So the acknowledgement names a failure of it, and belongs to
    whichever outage holds that failure, however far back results that arrive late move
    its start. The check's next outage does not hold it.
    """

    __tablename__ = "outage_acknowledgements"
    __table_args__ = (
        Index("idx_outage_acknowledgements_check", "check_id", "failed_at"),
    )

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        nullable=False,
        comment="The check that is down",
    )

    failed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="A failure of the outage: its newest when it was acknowledged",
    )

    acknowledged_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, comment="When it was acknowledged"
    )

    acknowledged_by: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Username of who did, kept when the user is gone",
    )

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return (
            f"<OutageAcknowledgement(id={self.id}, check_id={self.check_id}, "
            f"failed_at={self.failed_at})>"
        )
