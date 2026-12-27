"""Notification delivery worker — delivers the alert notifications queued in
`notification_logs`, off every request and every transaction that decides them.

Single asyncio task launched in main.py lifespan. It keeps a pool of
`DELIVERY_SLOTS` attempts in flight and claims more as slots free, so one
slow attempt never holds up the rest: rows are claimed FOR UPDATE SKIP LOCKED
in a short transaction and marked `sending` under a lease, each is delivered
with no transaction open, and each outcome is recorded as it comes, in a
short transaction of its own (`NotificationDeliveryCoreService`). Slots are
claimed in turn across providers, the one with the fewest attempts in flight
first; no provider has more than `PROVIDER_SHARE` in flight, counted across
every server process (its `sending` rows under a live lease); and a provider
with nothing in flight anywhere is given its first due row even when every
slot is held, one attempt past the pool's slots for each such provider (up
to `IDLE_PROVIDER_EXTRA` a claim). So providers whose every attempt waits out
its timeout leave the others theirs. Several server processes each run one;
SKIP LOCKED keeps them off each other's rows. A graceful stop records every
attempt that ended and hands back the rows of those it cut off, due again at
once; a row whose worker died mid-delivery is claimed again once its lease
lapses.
"""

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.background._ending import end_worker
from app.core import pass_beats
from app.core.datetime_utils import utc_now
from app.db import worker_session
from app.schemas.notification_delivery_schema import ClaimedDelivery, DeliveryOutcome
from app.services.core.notification_delivery_core_service import (
    NotificationDeliveryCoreService,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.background.notification_delivery_worker")

# Opens one transaction: committed on a clean exit, rolled back on an error.
SessionOpener = Callable[[], AbstractAsyncContextManager[AsyncSession]]

_worker_task: asyncio.Task[None] | None = None
# Attempts in flight at once.
DELIVERY_SLOTS = 20
# The most attempts one provider may have in flight, across every server
# process.
PROVIDER_SHARE = 10
# The most attempts one claim starts past the free slots, one each for
# providers with nothing in flight.
IDLE_PROVIDER_EXTRA = 20
_POLL_IDLE_SECONDS = 1.0
_POLL_ERROR_BACKOFF_SECONDS = 5.0


class DeliveryPool:
    """The attempts in flight, claimed as slots free and recorded as they end.

    Claims and records run one at a time on the caller's task, each in a
    transaction `open_session` opens; only the attempts run side by side,
    and they touch no session.
    """

    def __init__(
        self, open_session: SessionOpener, *, now: datetime | None = None
    ) -> None:
        self._open_session = open_session
        self._now = now
        self._in_flight: dict[asyncio.Task[DeliveryOutcome], ClaimedDelivery] = {}
        self.attempts = 0

    @property
    def busy(self) -> bool:
        """Whether any attempt is in flight."""
        return bool(self._in_flight)

    def _clock(self) -> datetime:
        return self._now or utc_now()

    async def fill(self) -> int:
        """Claim due rows for the free slots, in turn across providers and
        within each provider's share, and the first due row of each provider
        with nothing in flight, slot or no slot, and start their attempts;
        how many rows the claim took, those it ended without an attempt
        included (each may free the next row of its alert, subject and
        provider)."""
        free = max(0, DELIVERY_SLOTS - len(self._in_flight))
        async with self._open_session() as db:
            batch = await NotificationDeliveryCoreService.claim_due(
                db,
                self._clock(),
                free,
                provider_share=PROVIDER_SHARE,
                # Its own attempts, recorded or not: never claimed twice here,
                # even once a record that kept failing outlasts the lease.
                idle_limit=IDLE_PROVIDER_EXTRA,
                own_ids=[claimed.log_id for claimed in self._in_flight.values()],
            )
        for claimed in batch.deliveries:
            attempt = asyncio.create_task(
                NotificationDeliveryCoreService.deliver(claimed, batch.network)
            )
            self._in_flight[attempt] = claimed
        self.attempts += len(batch.deliveries)
        return len(batch.deliveries) + batch.ended

    async def settle(self, timeout: float | None) -> None:
        """Wait up to `timeout` (None: no limit) for an attempt to end, and
        record every attempt that has ended."""
        if not self._in_flight:
            return
        ended, _ = await asyncio.wait(
            self._in_flight, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        for attempt in ended:
            await self._record(attempt)

    async def _record(self, attempt: asyncio.Task[DeliveryOutcome]) -> None:
        """Record an ended attempt's outcome. It stays in flight until the
        record commits, so a stop that interrupts the record records it
        again rather than losing it."""
        claimed = self._in_flight[attempt]
        async with self._open_session() as db:
            await NotificationDeliveryCoreService.record(
                db, claimed, attempt.result(), self._clock()
            )
        del self._in_flight[attempt]

    async def cancel(self) -> None:
        """Stop every attempt in flight and hand back the rows of those it
        cut off, due again at once; an attempt that had already ended is
        recorded, never sent again. A row the hand-back or the record cannot
        reach (the database gone) is claimed again once its lease lapses."""
        for attempt in self._in_flight:
            attempt.cancel()
        await asyncio.gather(*self._in_flight, return_exceptions=True)
        cut_off: list[ClaimedDelivery] = []
        for attempt, claimed in list(self._in_flight.items()):
            if attempt.cancelled() or attempt.exception() is not None:
                cut_off.append(claimed)
                del self._in_flight[attempt]
                continue
            try:
                await self._record(attempt)
            except Exception:
                logger.exception(
                    "Ended notification not recorded; its lease recovers it"
                )
        self._in_flight.clear()
        if not cut_off:
            return
        try:
            async with self._open_session() as db:
                released = await NotificationDeliveryCoreService.release(
                    db, cut_off, self._clock()
                )
        except Exception:
            logger.exception(
                "Cut-off notifications not handed back; their leases recover them"
            )
            return
        logger.info(
            "Cut-off notifications handed back",
            extra={"cut_off": len(cut_off), "released": released},
        )


async def deliver_due_notifications(
    open_session: SessionOpener = worker_session,
    *,
    now: datetime | None = None,
) -> int:
    """Deliver until nothing is due and nothing is in flight: the pool the
    worker runs, run to idle.

    Args:
        open_session: Opens each claim's and each record's transaction.
        now: The instant due rows, leases and retries are judged by (the
            clock, by default).

    Returns:
        How many attempts were made.
    """
    pool = DeliveryPool(open_session, now=now)
    try:
        while True:
            taken = await pool.fill()
            if pool.busy:
                await pool.settle(timeout=None)
            elif not taken:
                return pool.attempts
    finally:
        await pool.cancel()


async def _notification_delivery_loop() -> None:
    """Main worker loop. Runs until cancelled."""
    logger.info("Notification delivery worker started")
    pass_beats.beat(pass_beats.DELIVERIES)
    pool = DeliveryPool(worker_session)
    try:
        while True:
            try:
                taken = await pool.fill()
                if pool.busy:
                    # Wakes for an attempt that ends, or to claim rows that
                    # came due meanwhile.
                    await pool.settle(timeout=_POLL_IDLE_SECONDS)
                elif not taken:
                    await asyncio.sleep(_POLL_IDLE_SECONDS)
                pass_beats.beat(pass_beats.DELIVERIES)
            except asyncio.CancelledError:
                logger.info("Notification delivery worker cancelled")
                break
            except Exception:
                logger.exception("Notification delivery pass crashed")
                await asyncio.sleep(_POLL_ERROR_BACKOFF_SECONDS)
    finally:
        await pool.cancel()


def start_notification_delivery_worker() -> None:
    """Start the loop (once)."""
    global _worker_task
    if _worker_task is not None and not _worker_task.done():
        logger.warning("Notification delivery worker already running")
        return
    _worker_task = asyncio.create_task(
        _notification_delivery_loop(), name="notification_delivery_worker"
    )


async def stop_notification_delivery_worker() -> None:
    """Stop the loop. A delivery cut off here is claimed again when its lease
    lapses, by this server once restarted or by another."""
    global _worker_task
    if _worker_task is None:
        return
    await end_worker(_worker_task, "notification_delivery")
    _worker_task = None
    logger.info("Notification delivery worker stopped")
