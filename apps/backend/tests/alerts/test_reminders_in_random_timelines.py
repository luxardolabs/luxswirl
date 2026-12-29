"""Who is told of an outage, over random timelines run against the real code and
database: checks that fail and recover, providers that are down, refuse, answer late, are
switched off or at their rate limit, snoozes and maintenance windows.

Each provider is held to the rule by itself (`alert_resend_core_service`): told of every
outage it could be told of, never more often or sooner than the settings ask, and told of
the end of each it was told of.
"""

from __future__ import annotations

import random
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
from app.background.alert_decision_worker import judge_released_alerts
from app.core.datetime_utils import utc_now as real_now
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.notification_provider_model import NotificationProvider
from app.notifications.providers.base import NotificationContext
from fixtures.alert_scene import Scene, make_scene
from fixtures.factories import (
    make_alert_notification_mapping,
    make_notification_provider,
)
from fixtures.maintenance import open_window
from fixtures.outbox import deliver_in
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SEEDS = range(12)
# A provider that works this long, with nothing in its way, is told: the longest wait
# between two attempts, or after a refusal (an hour), and a result to ask at.
LONG_ENOUGH = 64
Span = tuple[int, int]


@dataclass
class Host:
    """One provider: how it is in each minute, and what it was sent."""

    name: str
    states: list[str]
    limit: tuple[int, int] | None
    row: NotificationProvider | None = None
    # The minute, whether it was a recovery, the result's time and the row's id.
    got: list[tuple[int, bool, datetime, UUID | None]] = field(default_factory=list)


def _spans(rng: random.Random, minutes: int, quiet: Span, loud: Span) -> list[Span]:
    """Random spans, `loud` long, with `quiet` between them."""
    spans: list[Span] = []
    at = rng.randint(*quiet)
    while at < minutes:
        end = at + rng.randint(*loud)
        spans.append((at, end))
        at = end + rng.randint(*quiet)
    return spans


def _within(spans: list[Span], minute: int) -> bool:
    return any(start <= minute < end for start, end in spans)


class Timeline:
    """One seed's story: what is to happen in each minute, then what did."""

    MINUTES = 420

    def __init__(self, seed: int) -> None:
        rng = random.Random(seed)
        self.start = real_now() + timedelta(minutes=1)
        self.minute = 0
        self.every = rng.choice([1, 2, 3])
        self.interval = rng.choice([None, 5, 15, 30, 60, 120])
        self.after = rng.choice([None, None, 3, 5, 10])
        self.most = rng.choice([None, 0, 1, 1, 2, 3])
        self.down = _spans(rng, self.MINUTES, (5, 60), (20, 240))
        blocked = rng.random() < 0.3
        self.snoozed = _spans(rng, self.MINUTES, (30, 200), (5, 60)) if blocked else []
        blocked = rng.random() < 0.3
        self.windows = _spans(rng, self.MINUTES, (40, 250), (10, 60)) if blocked else []
        self.hosts = [self._host(rng, n) for n in range(rng.choice([1, 2, 2, 3]))]

    def _host(self, rng: random.Random, n: int) -> Host:
        states = ["ok"] * self.MINUTES
        if rng.random() < 0.85:
            for start, end in _spans(rng, self.MINUTES, (0, 120), (1, 90)):
                how = rng.choice(["down", "down", "refuses", "refuses", "late", "off"])
                for minute in range(start, min(end, self.MINUTES)):
                    states[minute] = how
        limit = (
            (rng.randint(1, 3), rng.choice([30, 60])) if rng.random() < 0.2 else None
        )
        return Host(f"p{n}.example.test", states, limit)

    def now(self) -> datetime:
        return self.start + timedelta(minutes=self.minute)

    def outage_at(self, at: datetime) -> int | None:
        """Which outage a result of that time is of; None for one that passed."""
        minute = round((at - self.start).total_seconds() / 60)
        return next((n for n, (a, b) in enumerate(self.down) if a <= minute < b), None)

    def ended_at(self, at: datetime) -> int | None:
        """Which outage a passing result of that time ends."""
        minute = round((at - self.start).total_seconds() / 60)
        ended = [n for n, (_, b) in enumerate(self.down) if b <= minute]
        return ended[-1] if ended else None

    async def send(self, provider: Any, context: NotificationContext) -> bool:
        name = httpx.URL(provider.config["post_url"]).host
        host = next(each for each in self.hosts if each.name == name)
        state = host.states[self.minute]
        if state == "down":
            raise httpx.ConnectError("refused")
        if state == "refuses":
            request = httpx.Request("POST", "https://example.test")
            raise httpx.HTTPStatusError(
                "no", request=request, response=httpx.Response(404, request=request)
            )
        host.got.append(
            (
                self.minute,
                context.is_recovery,
                datetime.fromisoformat(str(context.timestamp)),
                context.notification_id,
            )
        )
        if state == "late":
            provider.handover.given = True
            raise httpx.ReadTimeout("no answer")
        return True

    async def run(self, db: AsyncSession) -> None:
        scene = await self._set(db)

        @asynccontextmanager
        async def same_session() -> AsyncIterator[AsyncSession]:
            yield db

        for minute in range(self.MINUTES):
            self.minute = minute
            for host in self.hosts:
                assert host.row is not None
                host.row.is_enabled = host.states[minute] != "off"
            for start, end in self.snoozed:
                if minute == start:
                    await self._snooze(db, end)
            for start, end in self.windows:
                if minute == start:
                    await open_window(
                        db, checks=[scene.check.id], since=0, left=end - start
                    )
            scene.agents[0].last_seen = self.now()
            await db.flush()
            if minute % self.every == 0:
                failing = _within(self.down, minute)
                await scene.store(scene.agents[0], self.now(), not failing)
            await judge_released_alerts(same_session)
            await deliver_in(db, now=self.now())

    async def _set(self, db: AsyncSession) -> Scene:
        scene = await make_scene(
            db,
            alert={"resend_interval_minutes": self.interval, "max_resends": self.most},
            resend_notification_after=self.after,
            interval_seconds=self.every * 60,
        )
        for host in self.hosts:
            row = scene.provider
            if host is not self.hosts[0]:
                row = make_notification_provider()
                db.add(row)
                await db.flush()
                db.add(
                    make_alert_notification_mapping(
                        alert_id=scene.alert.id, notification_provider_id=row.id
                    )
                )
            row.config = {**row.config, "post_url": f"https://{host.name}/hook"}
            if host.limit is not None:
                row.rate_limit_count, row.rate_limit_window_minutes = host.limit
            host.row = row
        await db.flush()
        return scene

    async def _snooze(self, db: AsyncSession, end: int) -> None:
        await db.execute(
            update(AlertCheckMapping).values(
                snoozed_until=self.start + timedelta(minutes=end)
            )
        )

    def told(self, host: Host, outage: int) -> list[tuple[int, int]]:
        """The first and last minute each notice of the outage reached the provider."""
        seen: dict[UUID | None, tuple[int, int]] = {}
        for minute, is_recovery, at, row_id in host.got:
            if not is_recovery and self.outage_at(at) == outage:
                first = seen.get(row_id, (minute, minute))[0]
                seen[row_id] = (first, minute)
        return list(seen.values())

    def works(self, host: Host, start: int, end: int) -> bool:
        """Whether nothing is in the provider's way in any minute of that span."""
        return end <= self.MINUTES and all(
            host.states[minute] == "ok"
            and not _within(self.snoozed, minute)
            and not _within(self.windows, minute)
            for minute in range(start, end)
        )

    def wrongs(self) -> list[str]:
        """What broke the rule."""
        found: list[str] = []
        for host in self.hosts:
            ends = {self.ended_at(at) for _, up, at, _ in host.got if up}
            wait = LONG_ENOUGH + (host.limit[1] if host.limit else 0)
            for n, (start, end) in enumerate(self.down):
                told = self.told(host, n)
                who = f"{host.name}, outage {n} ({start} to {end}), told {told}"
                able = next(
                    (
                        minute
                        for minute in range(start, min(end, self.MINUTES) - wait)
                        if self.works(host, minute, minute + wait)
                    ),
                    None,
                )
                if able is not None and (not told or told[0][0] > able + wait):
                    found.append(f"not told though it worked from {able}: {who}")
                if self.most is not None and len(told) > 1 + self.most:
                    found.append(f"told more often than {self.most} reminders: {who}")
                found += [
                    f"reminded too soon: {who}"
                    for (_, before), (after, _) in zip(told, told[1:], strict=False)
                    if not self._due(before, after)
                ]
                if (
                    told
                    and host.limit is None
                    and self.works(host, end, end + LONG_ENOUGH)
                    and n not in ends
                ):
                    found.append(f"not told of the end: {who}")
        return found

    def _due(self, before: int, after: int) -> bool:
        """Whether a reminder at minute `after` was due, the last told at `before`."""
        if self.interval is not None and after - before >= self.interval - 1:
            return True
        failures = sum(
            minute % self.every == 0 and _within(self.down, minute)
            # Decided up to a minute before it was delivered, it counts from then.
            for minute in range(before, after + 1)
        )
        return self.after is not None and failures >= self.after

    def __repr__(self) -> str:
        return (
            f"interval {self.interval}, after {self.after}, max {self.most}, a result "
            f"every {self.every} min, down {self.down}, snoozed {self.snoozed}, "
            f"windows {self.windows}, limits {[host.limit for host in self.hosts]}"
        )


@pytest.fixture
def clock() -> Iterator[Any]:
    """Runs a timeline's clock in place of the server's, wherever it is read."""
    patches: list[Any] = []

    def run_by(timeline: Timeline) -> None:
        for name, module in list(sys.modules.items()):
            if name.startswith(("app.", "fixtures.")) and hasattr(module, "utc_now"):
                patches.append(patch.object(module, "utc_now", timeline.now))
        patches.append(
            patch(
                "app.notifications.providers.webhook.WebhookNotificationProvider.send",
                lambda provider, context: timeline.send(provider, context),
            )
        )
        for each in patches:
            each.start()

    yield run_by
    for each in patches:
        each.stop()


@pytest.mark.parametrize("seed", SEEDS)
async def test_every_provider_is_told_by_the_rule(
    db: AsyncSession, clock: Any, seed: int
) -> None:
    timeline = Timeline(seed)
    clock(timeline)
    await timeline.run(db)
    assert timeline.wrongs() == [], timeline
