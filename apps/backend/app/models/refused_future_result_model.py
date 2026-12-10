"""
Refused future results - the ids of an agent's results refused as stamped ahead.

A report refuses a result stamped more than five minutes past the server's
clock and counts it on the agent (`agents.future_refused_count`). Each refused
result's id is kept here, unique per agent, so a report sent again (an agent
that never got the answer) counts its refused results no second time: the
count grows only by the ids a report actually adds. Rows older than the window
the count is shown for are purged (`job_purge.py`).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base


class RefusedFutureResult(Base):
    """A result of an agent refused as stamped ahead, counted once."""

    __tablename__ = "refused_future_results"
    __table_args__ = (Index("idx_refused_future_results_refused_at", "refused_at"),)

    agent_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("agents.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The agent that sent the result",
    )

    result_id: Mapped[UUID] = mapped_column(
        Uuid,
        primary_key=True,
        comment=(
            "The result's id as the agent sent it, or one derived from its check "
            "and timestamp when it sent none"
        ),
    )

    refused_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="When the result was refused",
    )
