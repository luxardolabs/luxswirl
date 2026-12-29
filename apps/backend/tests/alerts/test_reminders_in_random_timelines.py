"""Who is told of an outage, over random timelines run against the real code and
database: checks that fail and recover, providers that are down, refuse, answer late, are
switched off or at their rate limit, one put on the alert in mid-outage, snoozes,
maintenance windows, the log purged of what is older than it is kept, and the alert's
trigger changed for the other of the same meaning.

Each provider is held to the rule by itself (`alert_resend_core_service`): told of every
outage it could be told of, never more often or sooner than the settings ask, and told of
the end of each it was told of. One put on during an outage is told of it at once while
nobody was, else with the reminders.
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
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.enum_model import AlertTriggerType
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

# Six as they come, and six in which every other provider refuses the outage one is put
# on during, or the log is purged between two outages a provider did not hear all of.
SEEDS = [*range(6), 115, 118, 152, 162, 176, 216]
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
    # The minute it is put on the alert.
    joins: int = 0
    row: NotificationProvider | None = None
    # The minute, whether it was a recovery, the result's time and the row's id.
    got: list[tuple[int, bool, datetime, UUID | None]] = field(default_factory=list)
    # The minute of each attempt, and the result's time.
    tried: list[tuple[int, datetime]] = field(default_factory=list)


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
        self.tells_ends = rng.random() < 0.8
        # How many minutes the log is kept, and when it is purged.
        self.kept = rng.choice([90, 120, 150]) if seed % 3 else None
        self.purges = set(rng.sample(range(self.MINUTES), 40)) if self.kept else set()
        self.renamed = (
            set(rng.sample(range(self.MINUTES), 3)) if seed % 4 == 1 else set()
        )
        if self.kept and len(self.down) > 1 and rng.random() < 0.7:
            self._outlive_the_log(rng, self.kept)
        if seed % 2 == 0:
            self._put_one_on(rng)

    def _outlive_the_log(self, rng: random.Random, kept: int) -> None:
        """Have a provider hear neither the end of the outage before the last nor the
        last, until the log no longer holds the first of them."""
        (_, over), (start, _) = self.down[-2:]
        self.down[-1] = (start, self.MINUTES)
        self._refuse(rng.choice(self.hosts), over, over + kept + rng.randint(1, 40))

    def _put_one_on(self, rng: random.Random) -> None:
        """Have a provider put on during an outage, most often one that every other
        refuses."""
        start, end = max(self.down, key=lambda span: span[1] - span[0])
        joining = self._host(rng, len(self.hosts))
        joining.limit = None
        joining.joins = min(start + rng.randint(1, 90), end - 1)
        if rng.random() < 0.6:
            for host in self.hosts:
                self._refuse(host, start, end)
            joining.states = ["ok"] * self.MINUTES
        self.hosts.append(joining)

    def _refuse(self, host: Host, start: int, end: int) -> None:
        """Have the provider refuse all it is sent in that span."""
        end = min(end, self.MINUTES)
        host.states[start:end] = ["refuses"] * max(end - start, 0)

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
        host.tried.append((self.minute, datetime.fromisoformat(str(context.timestamp))))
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
                if minute == host.joins:
                    await self._put_on(db, scene, host.row)
            if minute in self.renamed:
                scene.alert.trigger_type = (
                    AlertTriggerType.STATUS_CHANGE
                    if scene.alert.trigger_type == AlertTriggerType.REPEATED_FAILURE
                    else AlertTriggerType.REPEATED_FAILURE
                )
            if self.kept and minute in self.purges:
                await NotificationLogCRUD.delete_older_than(
                    db, self.now() - timedelta(minutes=self.kept)
                )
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
            alert={
                "resend_interval_minutes": self.interval,
                "max_resends": self.most,
                "notify_on_recovery": self.tells_ends,
            },
            resend_notification_after=self.after,
            interval_seconds=self.every * 60,
        )
        for host in self.hosts:
            row = scene.provider
            if host is not self.hosts[0]:
                row = make_notification_provider()
                db.add(row)
            row.config = {**row.config, "post_url": f"https://{host.name}/hook"}
            if host.limit is not None:
                row.rate_limit_count, row.rate_limit_window_minutes = host.limit
            host.row = row
        await db.flush()
        return scene

    async def _put_on(
        self, db: AsyncSession, scene: Scene, row: NotificationProvider
    ) -> None:
        if row is not scene.provider:
            db.add(
                make_alert_notification_mapping(
                    alert_id=scene.alert.id, notification_provider_id=row.id
                )
            )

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
            for n, (start, end) in enumerate(self.down):
                told = self.told(host, n)
                who = f"{host.name}, outage {n} ({start} to {end}), told {told}"
                by = self._told_by(host, n)
                if by is not None and (not told or told[0][0] > by):
                    found.append(f"not told by {by} though it worked: {who}")
                if told and self._joined_for_nothing(host, n):
                    found.append(f"put on at {host.joins}, told for no reason: {who}")
                if self.most is not None and len(told) > 1 + self.most:
                    found.append(f"told more often than {self.most} reminders: {who}")
                found += [
                    f"reminded too soon: {who}"
                    for (_, before), (after, _) in zip(told, told[1:], strict=False)
                    if not self._due(before, after)
                ]
                if (
                    told
                    and self.tells_ends
                    and host.limit is None
                    and self.works(host, end, end + LONG_ENOUGH)
                    and n not in ends
                ):
                    found.append(f"not told of the end: {who}")
            # What a snooze or a window held can end more outages than the one told of.
            if not self.snoozed and not self.windows:
                found += [
                    f"{host.name} told of the end of outage {n}, which nobody was told of"
                    for n in ends
                    if n is not None
                    and not any(self.told(each, n) for each in self.hosts)
                ]
            if ends and not self.tells_ends:
                found.append(f"{host.name} told of an end")
        return found

    def _told_by(self, host: Host, outage: int) -> int | None:
        """The minute by which the provider had to be told of the outage; None when it
        was never able to for long enough, or nothing was due to it."""
        start, end = self.down[outage]
        end = min(end, self.MINUTES)
        wait = LONG_ENOUGH + (host.limit[1] if host.limit else 0)
        for minute in range(max(start, host.joins), end - wait):
            if not self.works(host, minute, minute + wait):
                continue
            if host.joins <= start or not self._told_another(
                host, outage, minute + self.every + 1
            ):
                return minute + wait
            # Its first notice comes with the reminders, if there are any.
            waits = [self.interval] if self.interval is not None else []
            waits += [self.after * self.every] if self.after is not None else []
            by = minute + wait + min(waits, default=self.MINUTES)
            if by < end and self.works(host, minute, by):
                return by
        return None

    def _told_another(self, host: Host, outage: int, by: int) -> bool:
        """Whether another provider was told of the outage by that minute."""
        return any(
            told[0][0] <= by
            for each in self.hosts
            if each is not host and (told := self.told(each, outage))
        )

    def _joined_for_nothing(self, host: Host, outage: int) -> bool:
        """Whether nothing was due to a provider put on during the outage: another had
        been told, no reminder is set, and no other was sent anything of it since."""
        return (
            host.joins > self.down[outage][0]
            and self.interval is None
            and self.after is None
            and self._told_another(host, outage, host.joins - 1)
            and not any(
                minute >= host.joins and self.outage_at(at) == outage
                for each in self.hosts
                if each is not host
                for minute, at in each.tried
            )
        )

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
            f"windows {self.windows}, limits {[host.limit for host in self.hosts]}, "
            f"put on at {[host.joins for host in self.hosts]}, log kept {self.kept}, "
            f"purged at {sorted(self.purges)}, renamed at {sorted(self.renamed)}"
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
