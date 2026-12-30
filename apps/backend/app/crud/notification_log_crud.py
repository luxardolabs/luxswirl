"""
NotificationLog CRUD - database queries for notification log operations.
"""

from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import (
    Row,
    ScalarResult,
    Select,
    Text,
    and_,
    case,
    cast,
    delete,
    exists,
    false,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement

from app.core.alert_state import (
    CERTIFICATE_SAFE,
    CHECK_DOWN,
    CHECK_UP,
    OUTAGE_NEWS,
    OUTAGE_TRIGGERS,
    PARENT_DOWN,
    PLATFORM_END_TOLD_WITHIN,
    recorded_as,
    told_before,
)
from app.core.certificate import (
    CERTIFICATE_BAND,
    CERTIFICATE_UNREADABLE,
    warned_of,
)
from app.core.datetime_utils import utc_now
from app.crud._like import LIKE_ESCAPE, contains_pattern
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.enum_model import AlertTriggerType, NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.models.platform_problem_model import PlatformProblem

# The table-row select spans 15 columns; SQLAlchemy types only the first ten,
# and cannot know the outer-joined check columns may be NULL. Rows are
# validated into NotificationLogEntry in core, which carries the real types.
LogRowSelect = Select[*tuple[Any, ...]]
LogRow = Row[*tuple[Any, ...]]


# The alerts whose last row for a subject opens or closes an episode (an outage,
# a breach, a silence) that its next notification is judged against. An SSL
# expiry alert is not one: each result is judged on its own.
EPISODE_TRIGGERS = (
    AlertTriggerType.STATUS_CHANGE,
    AlertTriggerType.THRESHOLD,
    AlertTriggerType.REPEATED_FAILURE,
    AlertTriggerType.NO_DATA,
    AlertTriggerType.AGENT_OFFLINE,
    AlertTriggerType.PLATFORM_HEALTH,
)

# A notification the delivery worker has still to end.
_AWAITING = (
    NotificationStatus.PENDING,
    NotificationStatus.SENDING,
    NotificationStatus.RETRYING,
)


# A notification somebody received, or may have, whatever its delivery ended as:
# the one answer to "was anyone told?". A row sent by a release that did not
# record it is one by its status.
def _reached(row: Any) -> ColumnElement[bool]:
    return or_(row.status == NotificationStatus.SENT, row.reached.is_(True))


_REACHED = _reached(NotificationLog)


# A notification that warned of a certificate, in any band.
CERTIFICATE_WARNING = or_(
    NotificationLog.notification_hash.startswith(CERTIFICATE_BAND, autoescape=True),
    NotificationLog.notification_hash == CERTIFICATE_UNREADABLE,
)

# A notification a maintenance window puts off.
_PUT_OFF = and_(
    NotificationLog.held_by.is_not(None),
    NotificationLog.status.in_(
        [NotificationStatus.PENDING, NotificationStatus.RETRYING]
    ),
)


def _episode(row: Any) -> ColumnElement[str]:
    """What `row`'s state says of its subject, under one name: a check down or up by
    either trigger's (`recorded_as`), and an outage from before the alert was switched
    on again as that outage (`told_as`)."""
    state = row.notification_hash
    return case(
        (state.in_([*CHECK_DOWN, *map(told_before, CHECK_DOWN)]), "check:down"),
        (state.in_(CHECK_UP), "check:up"),
        else_=func.coalesce(func.replace(state, told_before(""), ""), ""),
    )


def _same_subject(one: Any, other: Any) -> ColumnElement[bool]:
    """Whether two rows are about the same: a check, an agent, or a problem of
    LuxSwirl's own (whose row can name the agent it is about too)."""
    return and_(
        one.check_id.is_not_distinct_from(other.check_id),
        one.agent_id.is_not_distinct_from(other.agent_id),
        one.platform_problem_id.is_not_distinct_from(other.platform_problem_id),
    )


def _about(row: NotificationLog) -> ColumnElement[bool]:
    """The rows about what `row` is about."""
    if row.platform_problem_id is not None:
        return NotificationLog.platform_problem_id == row.platform_problem_id
    if row.check_id is not None:
        return NotificationLog.check_id == row.check_id
    return NotificationLog.agent_id == row.agent_id


class Telling(NamedTuple):
    """One notification that reached somebody, or may have."""

    # How many of the outage's reminders it was; 0 for the first notice.
    number: int
    decided_at: datetime
    delivered_at: datetime | None
    # The result it was decided on, by its agent's clock.
    result_at: datetime | None

    def late_at(self, late: timedelta) -> datetime | None:
        """When it was delivered, if longer than `late` after it was decided."""
        if self.delivered_at is None or self.delivered_at - self.decided_at <= late:
            return None
        return self.delivered_at


class ProviderStanding(NamedTuple):
    """What became of one outage's notifications at one provider."""

    # The newest: what it is now, when it was decided, whether it reached somebody.
    status: NotificationStatus
    decided_at: datetime
    arrived: bool
    # Whether any awaits its delivery, and whether one no maintenance window puts off.
    awaiting: bool
    on_the_way: bool
    # The newest that reached somebody, or may have.
    told: Telling | None

    @property
    def times_told(self) -> int:
        """How many reached it: a purge of old rows leaves the newest, and its number."""
        return self.told.number + 1 if self.told else 0


class NotificationLogCRUD:
    """Database queries for notification logs."""

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_log(db: AsyncSession, log_entry: NotificationLog) -> NotificationLog:
        db.add(log_entry)
        await db.flush()
        await db.refresh(log_entry)
        return log_entry

    @staticmethod
    async def save_logs(db: AsyncSession) -> None:
        """Write the changed fields of the notification rows the session holds."""
        await db.flush()

    @staticmethod
    async def claim_due(
        db: AsyncSession,
        now: datetime,
        limit: int,
        *,
        provider_share: int,
        idle_limit: int,
        own_ids: Collection[UUID] = (),
    ) -> list[NotificationLog]:
        """Up to `limit` rows due for delivery, and beyond them the first due
        row of up to `idle_limit` providers with nothing in flight, locked
        FOR UPDATE SKIP LOCKED.

        Due: pending or retrying with `next_attempt_at` reached, or sending
        with its lease lapsed (its worker stopped). A row is held back while
        an earlier-decided row of the same alert, subject (check or agent)
        and provider still awaits delivery, so one subject's notifications
        reach a provider in the order they were decided: a recovery never
        overtakes its outage.

        A provider's rows in flight are its `sending` rows under a live
        lease, whichever server process holds them. Rows are taken in turn
        across providers, the provider with the fewest in flight first (each
        provider's own in decision order), and no provider is given more
        than `provider_share` in flight in all, so providers whose every
        attempt waits out its timeout never fill the slots between them. A
        provider with nothing in flight is given its first row whether or not
        a slot is free, so one that comes due while every slot is held by
        providers that never answer is not left waiting for one to free. A
        row in `own_ids` (this process's own attempts, still unrecorded) is
        never claimed, whatever its lease says.
        """
        earlier = aliased(NotificationLog)
        held_back = exists().where(
            earlier.alert_id == NotificationLog.alert_id,
            earlier.notification_provider_id
            == NotificationLog.notification_provider_id,
            _same_subject(earlier, NotificationLog),
            earlier.status.in_(_AWAITING),
            earlier.decision_seq < NotificationLog.decision_seq,
        )
        due = or_(
            and_(
                NotificationLog.status.in_(
                    [NotificationStatus.PENDING, NotificationStatus.RETRYING]
                ),
                NotificationLog.next_attempt_at <= now,
            ),
            and_(
                NotificationLog.status == NotificationStatus.SENDING,
                NotificationLog.lease_expires_at <= now,
            ),
        )
        in_flight = (
            select(
                NotificationLog.notification_provider_id.label("provider_id"),
                func.count().label("held"),
            )
            .where(
                NotificationLog.status == NotificationStatus.SENDING,
                NotificationLog.lease_expires_at > now,
            )
            .group_by(NotificationLog.notification_provider_id)
            .subquery()
        )
        ranked = (
            select(
                NotificationLog.id,
                NotificationLog.notification_provider_id,
                NotificationLog.decision_seq,
                func.row_number()
                .over(
                    partition_by=NotificationLog.notification_provider_id,
                    order_by=NotificationLog.decision_seq,
                )
                .label("rank"),
            )
            .where(due, ~held_back, NotificationLog.id.not_in(list(own_ids)))
            .subquery()
        )
        held = func.coalesce(in_flight.c.held, 0)
        turn = held + ranked.c.rank
        placed = (
            select(
                ranked.c.id,
                ranked.c.rank,
                held.label("held"),
                func.row_number()
                .over(order_by=(turn, ranked.c.decision_seq))
                .label("position"),
            )
            .select_from(
                ranked.outerjoin(
                    in_flight,
                    in_flight.c.provider_id == ranked.c.notification_provider_id,
                )
            )
            .where(turn <= provider_share)
            .subquery()
        )
        eligible = (
            select(placed.c.id, placed.c.position)
            .where(
                or_(
                    placed.c.position <= limit,
                    and_(placed.c.held == 0, placed.c.rank == 1),
                ),
            )
            .subquery()
        )
        result = await db.execute(
            select(NotificationLog)
            .join(eligible, eligible.c.id == NotificationLog.id)
            # The slots' rows first, then idle providers' by their place.
            .order_by(eligible.c.position)
            .limit(limit + idle_limit)
            .with_for_update(skip_locked=True, of=NotificationLog)
            # The rows as locked now, over any copy the session holds; and their
            # alert and provider loaded even when deleted since the decision,
            # so the claim can suppress the row for it (_refusal).
            .execution_options(populate_existing=True, include_deleted=True)
        )
        return list(result.scalars().all())

    @staticmethod
    async def release_attempts(
        db: AsyncSession, attempts: list[tuple[UUID, int]], now: datetime
    ) -> int:
        """Hand back rows whose attempts this process cut off (a graceful
        stop): each still `sending` for that attempt is due again at `now`,
        `retrying`, with no lease, so no process counts it in flight. How many
        were handed back."""
        released = 0
        for log_id, attempt in attempts:
            result = await db.execute(
                update(NotificationLog)
                .where(
                    NotificationLog.id == log_id,
                    NotificationLog.status == NotificationStatus.SENDING,
                    NotificationLog.attempts == attempt,
                )
                .values(
                    status=NotificationStatus.RETRYING,
                    next_attempt_at=now,
                    lease_expires_at=None,
                )
                .returning(NotificationLog.id)
            )
            released += result.scalar_one_or_none() is not None
        return released

    @staticmethod
    async def mark_sending(
        db: AsyncSession, log_id: UUID, *, lease_expires_at: datetime
    ) -> int:
        """Mark a claimed row `sending` for one more attempt, in one statement;
        the attempt's number."""
        result = await db.execute(
            update(NotificationLog)
            .where(NotificationLog.id == log_id)
            .values(
                status=NotificationStatus.SENDING,
                attempts=NotificationLog.attempts + 1,
                lease_expires_at=lease_expires_at,
            )
            .returning(NotificationLog.attempts)
        )
        attempt: int = result.scalar_one()
        return attempt

    @staticmethod
    async def finish_attempt(
        db: AsyncSession, log_id: UUID, attempt: int, values: dict[str, Any]
    ) -> bool:
        """Record an attempt's outcome on a row still claimed for that attempt.

        False when the row is gone (its alert or provider deleted) or another
        worker claimed it since (this worker's lease lapsed): that worker's
        outcome is the row's.
        """
        result = await db.execute(
            update(NotificationLog)
            .where(
                NotificationLog.id == log_id,
                NotificationLog.status == NotificationStatus.SENDING,
                NotificationLog.attempts == attempt,
            )
            .values(**values)
            .returning(NotificationLog.id)
        )
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def count_delivered_for_provider_since(
        db: AsyncSession,
        provider_id: UUID,
        since: datetime,
        *,
        now: datetime,
        excluding: UUID,
    ) -> int:
        """A provider's deliveries that count against its rate limit: those
        that reached somebody, or may have (`_REACHED`), at `since` or later,
        by when their delivery ended (one still tried again, or from before
        delivery was recorded, by its decision), and every one being sent now,
        under a lease still live at `now`. One the limit held back was not sent
        and does not count.

        The row `excluding` (the one being judged) is never counted, and
        neither is a `sending` row whose lease has lapsed: its worker stopped
        mid-attempt, so it is due again, not in flight.
        """
        ended_at = func.coalesce(NotificationLog.delivered_at, NotificationLog.sent_at)
        result = await db.execute(
            select(func.count())
            .select_from(NotificationLog)
            .where(
                NotificationLog.notification_provider_id == provider_id,
                NotificationLog.id != excluding,
                or_(
                    and_(
                        NotificationLog.status == NotificationStatus.SENDING,
                        NotificationLog.lease_expires_at > now,
                    ),
                    and_(_REACHED, ended_at >= since),
                ),
            )
        )
        return result.scalar() or 0

    @staticmethod
    async def outage_standings(
        db: AsyncSession,
        row: NotificationLog,
        states: Collection[str],
        *,
        before: int | None = None,
    ) -> dict[UUID, ProviderStanding]:
        """What became, at each provider, of the newest outage recorded for `row`'s
        alert and subject (check or agent): its notifications are the rows in one of
        `states`, the outage's, since the alert was last in another, a parent's outage
        over the subject aside, for every provider; with no `states`, the rows of an
        early release that recorded none. For a certificate's warning, since
        any warning ended: those of the check's other certificates lie between. With
        `before`, the newest outage decided before that `decision_seq`."""
        seq = NotificationLog.decision_seq
        state = NotificationLog.notification_hash
        own = and_(
            NotificationLog.alert_id == row.alert_id,
            _about(row),
            or_(state.is_(None), state != PARENT_DOWN),
        )
        in_state = and_(own, state.in_(list(states)) if states else state.is_(None))
        another: ColumnElement[bool] = (
            state.not_in(list(states)) if states else state.is_not(None)
        )
        if any(warned_of(each) for each in states):
            another = and_(another, ~CERTIFICATE_WARNING)
        last = (
            select(func.max(seq))
            .where(in_state, *([seq < before] if before is not None else []))
            .scalar_subquery()
        )
        before_it = (
            select(func.coalesce(func.max(seq), 0))
            .where(
                own, or_(state.is_(None), another) if states else another, seq < last
            )
            .scalar_subquery()
        )
        provider = NotificationLog.notification_provider_id
        awaiting = NotificationLog.status.in_(_AWAITING)
        arrived = _REACHED
        told = (
            select(
                provider.label("provider_id"),
                NotificationLog.status,
                NotificationLog.sent_at,
                NotificationLog.delivered_at,
                NotificationLog.check_result_timestamp,
                NotificationLog.resend_count,
                arrived.label("arrived"),
                func.bool_or(awaiting).over(partition_by=provider).label("awaiting"),
                func.bool_or(and_(awaiting, ~_PUT_OFF))
                .over(partition_by=provider)
                .label("on_the_way"),
                func.row_number()
                .over(partition_by=provider, order_by=seq.desc())
                .label("back"),
                func.row_number()
                .over(partition_by=(provider, arrived), order_by=seq.desc())
                .label("back_among_such"),
            )
            .where(in_state, seq <= last, seq > before_it)
            .subquery()
        )
        # unbounded-reads: at most two rows a provider
        rows = await db.execute(
            select(told)
            .where(
                or_(told.c.back == 1, and_(told.c.arrived, told.c.back_among_such == 1))
            )
            .order_by(told.c.provider_id, told.c.back)
        )
        standings: dict[UUID, ProviderStanding] = {}
        for each in rows.all():
            telling = (
                Telling(
                    number=each.resend_count or 0,
                    decided_at=each.sent_at,
                    delivered_at=each.delivered_at,
                    result_at=each.check_result_timestamp,
                )
                if each.arrived
                else None
            )
            newest = standings.get(each.provider_id)
            standings[each.provider_id] = (
                newest._replace(told=telling)
                if newest is not None
                else ProviderStanding(
                    status=NotificationStatus(each.status),
                    decided_at=each.sent_at,
                    arrived=each.arrived,
                    awaiting=each.awaiting,
                    on_the_way=each.on_the_way,
                    told=telling,
                )
            )
        return standings

    @staticmethod
    async def ask_put_off_again(
        db: AsyncSession,
        alert_id: UUID,
        check_id: UUID | None,
        agent_id: UUID | None,
        platform_problem_id: UUID | None = None,
    ) -> None:
        """Have what a maintenance window put off about this subject claimed at once:
        it goes before the notification decided now, or gives way to it."""
        await db.execute(
            update(NotificationLog)
            .where(
                NotificationLog.alert_id == alert_id,
                NotificationLog.check_id.is_not_distinct_from(check_id),
                NotificationLog.agent_id.is_not_distinct_from(agent_id),
                NotificationLog.platform_problem_id.is_not_distinct_from(
                    platform_problem_id
                ),
                _PUT_OFF,
            )
            .values(next_attempt_at=func.now())
        )

    @staticmethod
    async def certificate_warnings(
        db: AsyncSession, alert_id: UUID, check_id: UUID | None
    ) -> set[str]:
        """The states an alert has recorded a warning of the check's certificate in."""
        rows = await db.scalars(
            select(NotificationLog.notification_hash)
            .where(
                NotificationLog.alert_id == alert_id,
                NotificationLog.check_id == check_id,
                NotificationLog.notification_hash.contains("ssl:"),
                NotificationLog.notification_hash != CERTIFICATE_SAFE,
            )
            .distinct()
        )
        return {state for state in rows if state is not None}

    @staticmethod
    async def outages_told(
        db: AsyncSession, check_id: UUID, provider_ids: Collection[UUID]
    ) -> list[NotificationLog]:
        """The newest notice that the check is down, of any alert, that each provider
        was sent, may have been, or is about to be."""
        # unbounded-reads: one row a provider
        result = await db.execute(
            select(NotificationLog)
            .where(
                NotificationLog.check_id == check_id,
                NotificationLog.notification_provider_id.in_(list(provider_ids)),
                NotificationLog.notification_hash.in_(CHECK_DOWN),
                or_(_REACHED, NotificationLog.status.in_(_AWAITING)),
            )
            .ext(distinct_on(NotificationLog.notification_provider_id))
            .order_by(
                NotificationLog.notification_provider_id,
                NotificationLog.decision_seq.desc(),
            )
        )
        return list(result.scalars())

    @staticmethod
    async def ended_since(db: AsyncSession, outage: NotificationLog) -> bool:
        """Whether the alert has recorded another state of the check than the outage
        `outage` tells of since, a parent's outage over it aside."""
        other = await db.scalar(
            select(NotificationLog.id)
            .where(
                NotificationLog.alert_id == outage.alert_id,
                NotificationLog.check_id == outage.check_id,
                NotificationLog.decision_seq > outage.decision_seq,
                NotificationLog.notification_hash.not_in({*CHECK_DOWN, PARENT_DOWN}),
            )
            .limit(1)
        )
        return other is not None

    @staticmethod
    async def followed(db: AsyncSession, row: NotificationLog) -> bool:
        """Whether the alert has decided anything since of `row`'s subject for the same
        provider, a parent's outage over it aside."""
        later = await db.scalar(
            select(NotificationLog.id)
            .where(
                NotificationLog.alert_id == row.alert_id,
                _same_subject(NotificationLog, row),
                NotificationLog.notification_provider_id
                == row.notification_provider_id,
                NotificationLog.decision_seq > row.decision_seq,
                NotificationLog.notification_hash.is_distinct_from(PARENT_DOWN),
            )
            .limit(1)
        )
        return later is not None

    @staticmethod
    async def on_their_way(
        db: AsyncSession, rows: Collection[NotificationLog]
    ) -> set[UUID]:
        """Which of `rows`, each one alert's newest for its subject (a check, or
        for all of them an agent), record an outage that has reached nobody and
        still awaits a delivery: read as `outage_standings` reads each, in one
        statement for each state they are in."""
        found: set[UUID] = set()
        first = next(iter(rows), None)
        if first is None:
            return found
        by_state: dict[frozenset[str], dict[UUID, UUID]] = {}
        for row in rows:
            subject_id = row.check_id or row.agent_id
            if row.notification_hash is not None and subject_id is not None:
                states = recorded_as(row.notification_hash)
                by_state.setdefault(states, {})[subject_id] = row.id
        for states, group in by_state.items():
            subject = (
                NotificationLog.check_id
                if first.check_id is not None
                else NotificationLog.agent_id
            )
            state = NotificationLog.notification_hash
            seq = NotificationLog.decision_seq
            # Where each subject's outage began: after its last row in another state.
            other = or_(state.is_(None), state.not_in([*states, PARENT_DOWN]))
            told = (
                select(
                    subject.label("subject"),
                    seq.label("seq"),
                    state.in_(list(states)).label("in_state"),
                    NotificationLog.status.in_(_AWAITING).label("awaiting"),
                    _REACHED.label("reached"),
                    func.max(case((other, seq), else_=0))
                    .over(partition_by=subject)
                    .label("before"),
                )
                .where(
                    NotificationLog.alert_id == first.alert_id,
                    subject.in_(list(group)),
                )
                .subquery()
            )
            on_the_way: ScalarResult[UUID] = await db.scalars(
                select(told.c.subject)
                .where(told.c.in_state, told.c.seq > told.c.before)
                .group_by(told.c.subject)
                .having(func.bool_or(told.c.awaiting), ~func.bool_or(told.c.reached))
            )
            found.update(group[subject_id] for subject_id in on_the_way)
        return found

    @staticmethod
    async def count_reached_or_awaiting(
        db: AsyncSession, since: Mapping[UUID, datetime]
    ) -> dict[UUID, int]:
        """How many notifications of each provider in `since` reached somebody, or may
        have, at its time there or later, and all that await their delivery to it, but
        those a maintenance window puts off: they may never be sent. A provider with
        none is left out."""
        if not since:
            return {}
        provider = NotificationLog.notification_provider_id
        ended_at = func.coalesce(NotificationLog.delivered_at, NotificationLog.sent_at)
        # unbounded-reads: one row a provider
        rows = await db.execute(
            select(provider.label("provider_id"), func.count().label("taken"))
            .where(
                provider.in_(list(since)),
                or_(
                    and_(NotificationLog.status.in_(_AWAITING), ~_PUT_OFF),
                    and_(_REACHED, ended_at >= case(dict(since), value=provider)),
                ),
            )
            .group_by(provider)
        )
        return {row.provider_id: row.taken for row in rows.all()}

    @staticmethod
    async def delete_older_than(db: AsyncSession, cutoff: datetime) -> int:
        """Delete notification log records older than cutoff, but those that can
        still decide a live alert's next notification about a check or an agent that
        still exists, for an alert whose notifications make an episode
        (`EPISODE_TRIGGERS`): of its last word on the subject, each provider's
        newest, and its newest that reached somebody, since whether and when it was
        told is its own. So an outage longer than the retention still ends with its
        recovery. What the alert has left since goes whole: of an outage that has
        ended nothing stays, or it would read as part of the next. Of a problem of
        LuxSwirl's own every word stays while it goes on, and after it for as long as
        its end may still have to be told. The number deleted."""
        newer = aliased(NotificationLog)

        def kept(
            row_subject: Any, newer_subject: Any, subject_id: Any
        ) -> ColumnElement[bool]:
            """The subject exists, and the row is its provider's newest in its state,
            which the alert has not left since."""
            later = and_(
                newer.alert_id == NotificationLog.alert_id,
                newer_subject == row_subject,
                newer.decision_seq > NotificationLog.decision_seq,
            )
            return and_(
                row_subject.is_not(None),
                exists().where(subject_id == row_subject),
                ~exists().where(
                    later,
                    newer.notification_provider_id
                    == NotificationLog.notification_provider_id,
                    newer.notification_hash.is_not_distinct_from(
                        NotificationLog.notification_hash
                    ),
                    or_(_reached(newer), ~_reached(NotificationLog)),
                ),
                ~exists().where(
                    later,
                    newer.notification_hash.is_distinct_from(PARENT_DOWN),
                    _episode(newer) != _episode(NotificationLog),
                ),
            )

        # The soft-delete hook keeps a deleted alert out of the `Alert` subquery.
        result = await db.execute(
            delete(NotificationLog)
            .where(
                NotificationLog.sent_at < cutoff,
                ~and_(
                    exists().where(
                        Alert.id == NotificationLog.alert_id,
                        Alert.trigger_type.in_(EPISODE_TRIGGERS),
                    ),
                    or_(
                        # They are few.
                        exists().where(
                            PlatformProblem.id == NotificationLog.platform_problem_id,
                            or_(
                                PlatformProblem.ended_at.is_(None),
                                PlatformProblem.ended_at
                                >= utc_now() - PLATFORM_END_TOLD_WITHIN,
                            ),
                        ),
                        kept(NotificationLog.check_id, newer.check_id, Check.id),
                        kept(NotificationLog.agent_id, newer.agent_id, Agent.id),
                    ),
                ),
            )
            .returning(NotificationLog.id)
        )
        return len(result.all())

    @staticmethod
    def _log_rows_query() -> LogRowSelect:
        """SELECT + joins for a notification-log table row.

        Uses the ORM (typed columns) so EncryptedString fields like
        ``Check.target`` are auto-decrypted on load. A raw ``text()`` SELECT of
        ``c.target`` returns the stored ciphertext instead — the reason this was
        rewritten off raw SQL.
        """
        return (
            select(
                NotificationLog.id,
                NotificationLog.sent_at,
                Alert.name.label("alert_name"),
                Alert.id.label("alert_id"),
                AlertCheckMapping.snoozed_until,
                NotificationProvider.friendly_name.label("provider_name"),
                Check.display_name,
                Check.check_type,
                Check.target,
                NotificationLog.status,
                NotificationLog.error_message,
                NotificationLog.check_success.label("success"),
                NotificationLog.check_latency_ms.label("latency_ms"),
                Check.id.label("check_id"),
                func.coalesce(
                    Agent.agent_name, Agent.hostname, cast(Agent.id, Text)
                ).label("agent_name"),
                NotificationLog.payload,
                NotificationLog.notification_hash,
                PlatformProblem.subject_name.label("platform_subject"),
            )
            .select_from(NotificationLog)
            .join(Alert, NotificationLog.alert_id == Alert.id)
            .join(
                NotificationProvider,
                NotificationLog.notification_provider_id == NotificationProvider.id,
            )
            .outerjoin(Check, Check.id == NotificationLog.check_id)
            .outerjoin(Agent, Agent.id == NotificationLog.agent_id)
            .outerjoin(
                PlatformProblem,
                PlatformProblem.id == NotificationLog.platform_problem_id,
            )
            .outerjoin(
                AlertCheckMapping,
                and_(
                    AlertCheckMapping.alert_id == Alert.id,
                    AlertCheckMapping.check_id == Check.id,
                ),
            )
            # The log is a history: a row whose alert or provider was deleted
            # since it was sent still lists, under the name it had.
            .execution_options(include_deleted=True)
        )

    @staticmethod
    def _count_query() -> Select[int]:
        """Row count over the same joins (search filters reference joined tables)."""
        return (
            select(func.count())
            .select_from(NotificationLog)
            .join(Alert, NotificationLog.alert_id == Alert.id)
            .join(
                NotificationProvider,
                NotificationLog.notification_provider_id == NotificationProvider.id,
            )
            .outerjoin(Check, Check.id == NotificationLog.check_id)
            .outerjoin(
                AlertCheckMapping,
                and_(
                    AlertCheckMapping.alert_id == Alert.id,
                    AlertCheckMapping.check_id == Check.id,
                ),
            )
            # Counts the rows _log_rows_query lists, deleted references included.
            .execution_options(include_deleted=True)
        )

    @staticmethod
    async def get_logs_paginated(
        db: AsyncSession,
        *,
        status: str | None = None,
        alert_id: UUID | None = None,
        notification_provider_id: UUID | None = None,
        search: str | None = None,
        since: datetime | None = None,
        ids: Collection[UUID] | None = None,
        about_outages: bool | None = None,
        limit: int = 25,
        skip: int = 0,
    ) -> tuple[list[LogRow], int]:
        """
        Get paginated notification logs with filters and joins.

        check_success and check_latency_ms are denormalized on
        notification_logs, so no join against check_results is needed.

        Returns:
            Tuple of (list of result rows, total count)
        """
        conditions = []
        if status:
            conditions.append(NotificationLog.status == status)
        if alert_id:
            conditions.append(NotificationLog.alert_id == alert_id)
        if notification_provider_id:
            conditions.append(
                NotificationLog.notification_provider_id == notification_provider_id
            )
        if ids is not None:
            conditions.append(NotificationLog.id.in_(list(ids)))
        if about_outages is not None:
            told = NotificationLogCRUD._tells_of_an_outage()
            conditions.append(told if about_outages else ~told)
        if since:
            conditions.append(NotificationLog.sent_at >= since)
        if search:
            pattern = contains_pattern(search)
            conditions.append(
                or_(
                    Alert.name.ilike(pattern, escape=LIKE_ESCAPE),
                    NotificationProvider.friendly_name.ilike(
                        pattern, escape=LIKE_ESCAPE
                    ),
                    Check.display_name.ilike(pattern, escape=LIKE_ESCAPE),
                )
            )

        count_stmt = NotificationLogCRUD._count_query()
        if conditions:
            count_stmt = count_stmt.where(*conditions)
        total = (await db.execute(count_stmt)).scalar() or 0

        stmt = NotificationLogCRUD._log_rows_query()
        if conditions:
            stmt = stmt.where(*conditions)
        stmt = stmt.order_by(NotificationLog.sent_at.desc()).limit(limit).offset(skip)
        result = await db.execute(stmt)

        return list(result.all()), total

    @staticmethod
    def _tells_of_an_outage() -> ColumnElement[bool]:
        """Whether a notification is about a check being down or up: by the state its
        row records, or by its alert's trigger where it records none."""
        state = NotificationLog.notification_hash
        return case(
            (NotificationLog.check_id.is_(None), false()),
            (
                state.is_(None),
                func.coalesce(Alert.trigger_type.in_(OUTAGE_TRIGGERS), false()),
            ),
            else_=state.in_(OUTAGE_NEWS),
        )

    @staticmethod
    async def outage_news(
        db: AsyncSession,
        since: datetime,
        *,
        check_ids: Collection[UUID] | None = None,
        limit: int,
    ) -> list[LogRow]:
        """The newest `limit` notifications about a check being down or up decided
        since `since`, of `check_ids` when given: the columns of `NotificationNews`,
        never the messages."""
        query = (
            select(
                NotificationLog.id,
                NotificationLog.check_id,
                NotificationLog.sent_at,
                NotificationLog.status,
                NotificationLog.reached,
                func.coalesce(
                    NotificationLog.notification_hash.in_(CHECK_UP), false()
                ).label("recovery"),
                NotificationLog.check_result_timestamp,
            )
            .join(Alert, NotificationLog.alert_id == Alert.id)
            .where(
                NotificationLog.check_id.is_not(None),
                NotificationLog.sent_at >= since,
                NotificationLogCRUD._tells_of_an_outage(),
            )
            .order_by(NotificationLog.sent_at.desc())
            .limit(limit)
            # A deleted alert's notifications were sent all the same.
            .execution_options(include_deleted=True)
        )
        if check_ids is not None:
            query = query.where(NotificationLog.check_id.in_(list(check_ids)))
        return list((await db.execute(query)).all())

    @staticmethod
    async def get_log_by_id(db: AsyncSession, log_id: UUID) -> LogRow | None:
        """
        Fetch a single notification log row by id, with the same shape as
        `get_logs_paginated` so the page partial can re-render it after a
        snooze toggle.

        Returns:
            Row with the columns expected by NotificationLogRow, or None.
        """
        stmt = NotificationLogCRUD._log_rows_query().where(NotificationLog.id == log_id)
        result = await db.execute(stmt)
        return result.first()

    @staticmethod
    async def get_all_alerts_for_dropdown(db: AsyncSession) -> list[Any]:
        """
        Get all alerts for filter dropdown.

        Returns:
            List of Row(id, name) objects
        """
        # Deleted alerts too: the log still lists the rows they sent.
        query = (
            select(Alert.id, Alert.name)
            .order_by(Alert.name)
            .execution_options(include_deleted=True)
        )
        # unbounded-reads: operator-defined alert rules, listed whole in a filter dropdown
        result = await db.execute(query)
        return [tuple(row) for row in result.all()]

    @staticmethod
    async def get_all_providers_for_dropdown(db: AsyncSession) -> list[Any]:
        """
        Get all notification providers for filter dropdown.

        Returns:
            List of Row(id, friendly_name) objects
        """
        # Deleted providers too: the log still lists the rows they sent.
        query = (
            select(
                NotificationProvider.id,
                NotificationProvider.friendly_name,
            )
            .order_by(NotificationProvider.friendly_name)
            .execution_options(include_deleted=True)
        )
        # unbounded-reads: operator-defined providers, listed whole in a filter dropdown
        result = await db.execute(query)
        return [tuple(row) for row in result.all()]

    @staticmethod
    async def get_status_counts(db: AsyncSession) -> list[Any]:
        """
        Get notification log counts grouped by status.

        Returns:
            List of Row(status, count) objects
        """
        query = select(
            NotificationLog.status,
            func.count(NotificationLog.id).label("count"),
        ).group_by(NotificationLog.status)
        # unbounded-reads: GROUP BY status, an enum of 8 members (NotificationStatus): at most 8 rows
        result = await db.execute(query)
        return [tuple(row) for row in result.all()]
