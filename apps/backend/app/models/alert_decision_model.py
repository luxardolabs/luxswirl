"""
Alert decision queue and cursors - the results awaiting their alert decisions.

A report stores its results and, in the same transaction, queues the key of
each one an alert evaluates (`AlertDecisionQueue`); it decides nothing. The
alert decision worker (`app/background/alert_decision_worker.py`) takes each
check's queued results oldest first, decides their alerts, writes each
notification as a `pending` row of `notification_logs` and moves the check's
cursor (`AlertDecisionCursor`) to the newest result it decided, all in one
short transaction per check. A queued result no newer than its check's cursor
is stale (a newer one was decided first) and is dropped undecided.

A late result (its agent was cut off and could not send it when it was due) says
nothing once a newer one is stored: an outage that was over when it arrived is not
told. So of each check's late results in a report only the newest is queued, with
where they begin (`late_from`), and it waits for a newer one until `due_at`.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base


class AlertDecisionQueue(Base):
    """A stored result whose alerts are still to be decided."""

    __tablename__ = "alert_decision_queue"

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The result's check",
    )

    result_timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        primary_key=True,
        comment="The result's timestamp: with check_id, its key in check_results",
    )

    late_from: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Timestamp of the oldest of the late results this one is the newest of; NULL for one sent in time",
    )

    due_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When a late result is decided if no newer one has arrived; NULL for one sent in time",
    )


class AlertDecisionCursor(Base):
    """How far a check's results have had their alerts decided."""

    __tablename__ = "alert_decision_cursors"

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The check",
    )

    decided_through: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="Timestamp of the newest decided result of an agent that runs the check",
    )
