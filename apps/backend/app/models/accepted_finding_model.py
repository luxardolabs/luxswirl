"""
Accepted finding model - what the Alerting page finds and an editor chose to leave so.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ARRAY, DateTime, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base, LenientStrEnum, UUIDPrimaryKeyMixin
from app.models.enum_model import AlertingFinding


class AcceptedFinding(Base, UUIDPrimaryKeyMixin):
    """
    One finding of the Alerting page that is left as it is on purpose.

    It holds while the finding says nothing worse than when it was accepted
    (`AlertingChoiceCoreService`).
    """

    __tablename__ = "accepted_findings"

    # None for one this release does not know (a later one's, after a rollback).
    finding: Mapped[AlertingFinding | None] = mapped_column(
        LenientStrEnum(AlertingFinding, 50),
        nullable=False,
        unique=True,
        comment="What was found (uncovered_checks, missing_check_down, missing_agent_offline, missing_no_data, missing_certificate, missing_platform_health)",
    )

    check_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(Uuid),
        nullable=False,
        comment="The checks accepted as covered by no alert (empty for a missing alert)",
    )

    accepted_by: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="The username of who accepted it"
    )

    accepted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, comment="When it was accepted"
    )

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return f"<AcceptedFinding(finding={self.finding!r})>"
