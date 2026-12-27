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

An agent that was cut off sends what it stored once it is back, by a loop of its own
beside its live reports. While it says that more is to follow (`AgentBacklog`), its
results wait, so they are judged together, in the order they were measured, whichever
came first. Of its late results of a check only the newest is queued, with where they
begin (`late_from`): one a newer result follows is never decided, so an outage that was
over when it arrived is not told.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base
from app.shared.tracing import TRACEPARENT_LENGTH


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

    agent_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        nullable=True,
        comment="The agent whose other results it waits for; NULL for one decided at once",
    )

    traceparent: Mapped[str | None] = mapped_column(
        String(TRACEPARENT_LENGTH),
        nullable=True,
        comment="The trace its decision goes on with (W3C traceparent); NULL while nothing is traced",
    )

    __table_args__ = (
        Index(
            "ix_alert_decision_queue_agent",
            "agent_id",
            "check_id",
            postgresql_where=text("agent_id IS NOT NULL"),
        ),
    )


class AgentBacklog(Base):
    """What an agent that was cut off last said of the results it stored."""

    __tablename__ = "agent_backlogs"

    agent_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("agents.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The agent",
    )

    since: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="When it first said that more was to follow, this time",
    )

    more_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Until when its results wait for the rest; NULL once it has sent it all",
    )

    late_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="Until when its newest late result of a check waits for a newer one",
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
