"""
Outage acknowledgement core service - "I'm on it", for one outage.

It tells everybody who reads the outage that somebody is, who and since when. It holds
back no notification: reminders and the recovery go out as they would. It belongs to the
outage it was given for and not to the check's next one.
"""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckNotFoundException, OutageNotOngoingException
from app.core.outage_span import OutageSpan
from app.core.telemetry import spanned
from app.crud.check_crud import CheckCRUD
from app.crud.outage_acknowledgement_crud import OutageAcknowledgementCRUD
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from app.schemas.outage_acknowledgement_schema import OutageAcknowledged
from app.services.core.check_core_service import CheckCoreService
from app.services.core.outage_core_service import OutageCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.outage_acknowledgement")


class OutageAcknowledgementCoreService:
    """Gives, reads and takes back acknowledgements."""

    @staticmethod
    @spanned()
    async def _of_each(
        db: AsyncSession, spans: Mapping[UUID, Sequence[OutageSpan]]
    ) -> dict[int, list[OutageAcknowledgement]]:
        """The acknowledgements of each check's outages, newest outage first, by the
        outage's `id()`, the one that counts first: the first one given."""
        found: dict[int, list[OutageAcknowledgement]] = defaultdict(list)
        older = []
        for given in await OutageAcknowledgementCRUD.list_of_checks(db, spans.keys()):
            of_check = spans[given.check_id]
            span = next((s for s in of_check if s.holds(given.failed_at)), None)
            if span is not None:
                found[id(span)].append(given)
            elif of_check and given.failed_at < of_check[-1].started_at:
                older.append((of_check[-1], given))
        later = await OutageCoreService.began_after(
            db, [(span, given.failed_at) for span, given in older]
        )
        unsure: dict[int, list[OutageAcknowledgement]] = defaultdict(list)
        for (span, given), is_later in zip(older, later, strict=True):
            if not is_later:
                unsure[id(span)].insert(0, given)
        # The results of then are dropped by now, so nothing says that it is another's.
        # Of several, the newest is the likeliest to be this one's.
        for outage, of_outage in unsure.items():
            found[outage] += of_outage
        return found

    @staticmethod
    @spanned(ids=("check_id",))
    async def _going_on(
        db: AsyncSession, check_id: UUID, started_at: datetime, stop: float | None
    ) -> OutageSpan:
        """The outage of the check that began at `started_at` and goes on, looked for
        until `stop` (`OutageCoreService`).

        Raises:
            OutageNotOngoingException: It is over, or was another
            CheckNotFoundException: The check is gone
        """
        await CheckCoreService.get_check_by_id(db, check_id)
        span = await OutageCoreService.going_on(db, check_id, utc_now(), stop=stop)
        if span is None or started_at > span.last_failed_at:
            raise OutageNotOngoingException()
        if started_at < span.started_at:
            (later,) = await OutageCoreService.began_after(db, [(span, started_at)])
            if later:
                raise OutageNotOngoingException()
        return span

    @staticmethod
    @spanned()
    async def of_outages(
        db: AsyncSession,
        spans: Mapping[UUID, Sequence[OutageSpan]],
        check_ids: Collection[UUID],
    ) -> dict[int, OutageAcknowledged]:
        """Who is on each outage of `check_ids`, by the outage's `id()`. `spans` holds
        each check's outages, newest first."""
        found = await OutageAcknowledgementCoreService._of_each(
            db, {check_id: spans[check_id] for check_id in check_ids}
        )
        return {
            outage: OutageAcknowledged.model_validate(given[0])
            for outage, given in found.items()
        }

    @staticmethod
    @spanned()
    async def version(db: AsyncSession) -> tuple[int, datetime | None]:
        """What changes whenever one is given or taken back."""
        return await OutageAcknowledgementCRUD.version(db)

    @staticmethod
    @spanned(ids=("check_id",))
    async def acknowledge(
        db: AsyncSession,
        username: str,
        check_id: UUID,
        started_at: datetime,
        *,
        stop: float | None = None,
    ) -> OutageAcknowledged:
        """Say that `username` is on the outage of the check that began at `started_at`
        and goes on. One that somebody is on already stays theirs.

        Raises:
            OutageNotOngoingException: It is over, or was another
            CheckNotFoundException: The check is gone, or went meanwhile
            CheckBusyException: Another transaction is deleting the check
        """
        span = await OutageAcknowledgementCoreService._going_on(
            db, check_id, started_at, stop
        )
        given = await OutageAcknowledgementCoreService._of_each(db, {check_id: [span]})
        if given:
            return OutageAcknowledged.model_validate(given[id(span)][0])
        if not await CheckCRUD.hold_existing(db, [check_id]):
            # Deleted since it was read.
            raise CheckNotFoundException("unknown", str(check_id))
        made = await OutageAcknowledgementCRUD.add(
            db,
            OutageAcknowledgement(
                check_id=check_id,
                failed_at=span.last_failed_at,
                acknowledged_at=utc_now(),
                acknowledged_by=username,
            ),
        )
        logger.info(
            "Outage acknowledged",
            extra={"username": username, "check_id": str(check_id)},
        )
        return OutageAcknowledged.model_validate(made)

    @staticmethod
    @spanned(ids=("check_id",))
    async def withdraw(
        db: AsyncSession,
        username: str,
        check_id: UUID,
        started_at: datetime,
        *,
        stop: float | None = None,
    ) -> None:
        """Say that nobody is on the outage of the check that began at `started_at` and
        goes on, whoever said that they were; nothing to do when nobody did.

        Raises:
            OutageNotOngoingException: It is over, or was another
            CheckNotFoundException: The check is gone
        """
        span = await OutageAcknowledgementCoreService._going_on(
            db, check_id, started_at, stop
        )
        found = await OutageAcknowledgementCoreService._of_each(db, {check_id: [span]})
        given = found.get(id(span), [])
        if not given:
            return
        await OutageAcknowledgementCRUD.delete_by_ids(db, [each.id for each in given])
        logger.info(
            "Outage acknowledgement withdrawn",
            extra={"username": username, "check_id": str(check_id)},
        )
