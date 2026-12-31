"""An agent watches its server, and tells its owner itself when nobody else would.

Alerts are the server's to send. An agent given a way of its own to tell somebody
(`emergency_settings`) speaks up when it has had no good answer to a heartbeat for
`TELL_AFTER`, or when the server has said in its answers for as long that it cannot send
alerts. The two are one outage, whatever turns it takes: one message as it begins, more
only for checks of this agent that begin to fail, `MORE_EVERY` apart at least, and one
when it is over.

Each heartbeat tells the watch how it went (`answered`, `refused`, `missed`), and the
watch's own clock decides: a heartbeat that never ends is missed all the same (`OVERDUE`).
A message a way did not take is tried again while the outage lasts, further and further
apart. Once it is over, what was never told is dropped.

What was told is kept on disk, so an agent restarted in an outage tells no one twice; an
outage not told yet is waited out again from the start, since a stopped agent knows
nothing of the time it was stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from uuid import uuid4

from app.agent.admission import Admission
from app.agent.emergency_message import (
    Failing,
    Message,
    Sender,
    back_message,
    failing_from,
    more_message,
    outage_message,
    plain,
    trial_message,
)
from app.agent.emergency_settings import EmergencySettings
from app.agent.emergency_ways import NotSentError, Way, ways_of
from app.shared.logger import get_logger

logger = get_logger("luxswirl.agent.server_watch")

# How long the trouble lasts before anybody is told: a restart or an update of the
# server is over by then.
TELL_AFTER = 300.0
# On top of it, the longest from one failed heartbeat to the answer of the next: a
# server back within TELL_AFTER is heard before anybody is told.
HEARD_WITHIN = 30.0
# The longest a watching agent waits between heartbeats, and after a failed one.
BEAT_EVERY = 60.0
BEAT_AGAIN_AFTER = 10.0
# With no word of how a heartbeat went for this long, one hangs.
OVERDUE = 120.0
# The least time between messages of checks that began to fail in an outage.
MORE_EVERY = 1800.0
# After a message was not taken: the first wait, doubled each time up to the longest.
TRY_AGAIN_AFTER = 30.0
TRY_AGAIN_AT_MOST = 900.0
TEST_AGAIN_AFTER = 3600.0
# How long the end of an outage that somebody was told of is still tried.
END_TRIED_FOR = 86400.0
# How often the watch looks.
LOOK_EVERY = 5.0

STATE_FILE = "server_watch.json"
_MOST_REASONS = 10


class Clock(Protocol):
    """What the watch goes by."""

    def monotonic(self) -> float: ...

    def now(self) -> datetime: ...


class _RealClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(UTC)


class _Check(Protocol):
    check_id: Any
    name: str


@dataclass
class _Outage:
    """The server out of reach, or unable to alert, from the first sign on."""

    id: str
    # Since when, as a message says it: the last good answer.
    since: datetime
    # Since when, by the clock that decides.
    began: float
    can_reach: bool
    why: list[str]


@dataclass
class _Told:
    """What one way was told, and how its last try went."""

    way: Way
    # The outage it was told of, until it is told of its end; and since when that was.
    outage: str | None = None
    since: datetime | None = None
    # The failing checks it was told of in it.
    checks: set[str] = field(default_factory=set)
    told_at: float = 0.0
    last_tried_at: datetime | None = None
    last_sent_at: datetime | None = None
    error: str | None = None
    # Whether these settings were ever tried.
    is_new: bool = True
    # When it may be tried again, and the times in a row it took nothing.
    not_before: float = 0.0
    refusals: int = 0
    test_not_before: float = 0.0
    # The id of the message being tried, the same at each try.
    trying: tuple[str, str] | None = None

    def try_at_once(self) -> None:
        self.not_before, self.refusals = 0.0, 0

    def message_id(self, what: str) -> str:
        if self.trying is None or self.trying[0] != what:
            self.trying = (what, str(uuid4()))
        return self.trying[1]


type _Purpose = Literal["outage", "more", "back", "test"]


@dataclass(frozen=True)
class _Due:
    """A message one way is to be given now, and what it tells of."""

    purpose: _Purpose
    message: Message
    outage: _Outage | None = None
    checks: frozenset[str] = frozenset()


class ServerWatch:
    """Judges the server by the agent's heartbeats, and tells of its outages."""

    def __init__(
        self,
        settings: EmergencySettings,
        config: dict[str, Any],
        admission: Admission,
        *,
        clock: Clock | None = None,
        ways: Sequence[Way] | None = None,
    ) -> None:
        self._settings = settings
        # Read as a message is made: a registration changes the agent's id.
        self._config = config
        self._admission = admission
        self._clock: Clock = clock or _RealClock()
        self._told = [_Told(way) for way in (ways or ways_of(settings))]
        self._path = Path(config.get("report_storage_path", "reports")) / STATE_FILE
        self._salt = secrets.token_bytes(16)
        self._fingerprint: str | None = None

        self._outage: _Outage | None = None
        # The server has just started, and does not know yet whether it can alert.
        self._settling = False
        self._can_alert = False
        self._last_missed = False
        # The last good answer; None before the first.
        self._answered_at: datetime | None = None
        self._ended_at: datetime | None = None
        self._ended = 0.0
        # The last word of how a heartbeat went.
        self._heard = self._clock.monotonic()
        self._started_at = self._clock.now()

        self._failing: dict[str, Failing] = {}
        self._newest: dict[str, float] = {}
        self._not_run: frozenset[str] = frozenset()
        self._saved = ""
        self._task: asyncio.Task[None] | None = None

    # ── What the agent tells it ──────────────────────────────────────────────

    def answered(self, answer: dict[str, Any]) -> None:
        """The server took a heartbeat. What it says of its own alerts decides: nothing
        at all (an older server) and an empty list are both good."""
        self._word()
        said = answer.get("cannot_alert", [])
        self._settling = said is None
        if said is None:
            # It has only just started. Who was told of an outage hears of its end once
            # the server knows that it can alert.
            if not self._is_told():
                self._answered_at = self._clock.now()
                self._end()
            return
        if isinstance(said, list) and said:
            why = [plain(reason) for reason in said[:_MOST_REASONS]]
            self._trouble(self._heard, can_reach=True, why=why)
            return
        self._can_alert = "cannot_alert" in answer
        self._answered_at = self._clock.now()
        self._end()

    def refused(self) -> None:
        """The server itself refused this agent: it is there, and the agent is not to
        watch it (disabled, deleted, its key replaced)."""
        self._word()
        self._settling = False
        self._answered_at = self._clock.now()
        self._end()

    def missed(self, began: float, why: str) -> None:
        """The heartbeat begun at `began` got no good answer."""
        self._word()
        self._last_missed = True
        self._settling = False
        self._trouble(began, can_reach=False, why=[why])

    def saw(self, result: dict[str, Any]) -> None:
        """A check of this agent has a result."""
        check_id, at = str(result.get("check_id")), result["timestamp"]
        if at < self._newest.get(check_id, 0.0):
            return
        self._newest[check_id] = at
        if result["success"]:
            self._failing.pop(check_id, None)
            for told in self._told:
                # Failing again, it is news again.
                told.checks.discard(check_id)
            return
        listed = self._settings.checks
        if listed is not None and str(result.get("display_name")) not in listed:
            self._failing.pop(check_id, None)
            return
        known = self._failing.get(check_id)
        since = known.since if known else datetime.fromtimestamp(at, UTC)
        self._failing[check_id] = failing_from(result, since)

    def runs(self, checks: Iterable[_Check]) -> None:
        """The checks this agent has now: what it knows of any other is forgotten. The
        log says which of the listed names none has, once for each change: a name
        mistyped would otherwise be found out in the outage."""
        checks = list(checks)
        ids = {str(check.check_id) for check in checks}
        self._failing = {k: v for k, v in self._failing.items() if k in ids}
        self._newest = {k: v for k, v in self._newest.items() if k in ids}
        if not checks or self._settings.checks is None:
            return
        not_run = self._settings.checks - {check.name for check in checks}
        if not_run and not_run != self._not_run:
            logger.warning(
                "Emergency alerts are set for checks this agent does not run",
                extra={"check_names": sorted(not_run)},
            )
        self._not_run = not_run

    # ── What it tells the agent ──────────────────────────────────────────────

    def clock(self) -> float:
        """The clock `missed` goes by."""
        return self._clock.monotonic()

    def next_beat_within(self) -> float:
        """The longest the agent may wait before its next heartbeat."""
        return BEAT_AGAIN_AFTER if self._last_missed else BEAT_EVERY

    def figures(self) -> dict[str, Any]:
        """What each heartbeat says of the watch."""

        def when(at: datetime | None) -> str | None:
            return at.isoformat() if at else None

        return {
            "test_every_days": self._settings.test_every_days,
            "ways": [
                {
                    "way": told.way.name,
                    "last_tried_at": when(told.last_tried_at),
                    "last_sent_at": when(told.last_sent_at),
                    "error": told.error,
                }
                for told in self._told
            ],
        }

    # ── The outage ───────────────────────────────────────────────────────────

    def _word(self) -> None:
        self._heard = self._clock.monotonic()
        self._last_missed = False

    def _is_told(self) -> bool:
        return any(told.outage is not None for told in self._told)

    def _trouble(self, began: float, *, can_reach: bool, why: list[str]) -> None:
        if self._outage is None:
            self._outage = _Outage(
                id=str(uuid4()),
                since=self._answered_at or self._started_at,
                began=began,
                can_reach=can_reach,
                why=why,
            )
            for told in self._told:
                told.try_at_once()
            return
        self._outage.can_reach, self._outage.why = can_reach, why

    def _end(self) -> None:
        if self._outage is None:
            return
        self._outage = None
        self._ended, self._ended_at = self._clock.monotonic(), self._clock.now()
        for told in self._told:
            told.try_at_once()

    def _notice_a_hang(self) -> None:
        now = self._clock.monotonic()
        if now - self._heard >= OVERDUE:
            why = "it did not answer in time"
            self._trouble(self._heard + BEAT_EVERY, can_reach=False, why=[why])

    # ── Telling ──────────────────────────────────────────────────────────────

    async def look(self) -> None:
        """Give each way what it is due, and keep on disk what was told."""
        self._notice_a_hang()
        await asyncio.gather(*(self._tell(told) for told in self._told))
        await self._save()

    async def _tell(self, told: _Told) -> None:
        due = self._due(told)
        if due is None:
            return
        told.last_tried_at = self._clock.now()
        what = f"{due.purpose}:{due.outage.id if due.outage else told.outage}"
        try:
            await told.way.send(due.message, told.message_id(what))
        except NotSentError as error:
            self._not_taken(told, due, str(error))
            return
        # swallowed-exceptions: said in the log by its type alone, since its text can
        # quote what was sent; the watch goes on and tries again.
        except Exception as error:
            logger.warning(
                "An emergency message failed unexpectedly",
                extra={"way": told.way.name, "error_type": type(error).__name__},
            )
            self._not_taken(told, due, "the message could not be sent")
            return
        logger.info(
            "Emergency message sent",
            extra={"way": told.way.name, "event": due.message.event},
        )
        told.last_sent_at, told.error, told.is_new = self._clock.now(), None, False
        told.trying = None
        told.try_at_once()
        if due.purpose == "back":
            told.outage, told.since, told.checks = None, None, set()
        elif due.outage is not None:
            told.outage, told.since = due.outage.id, due.outage.since
            # One that passed while this was sent is news when it fails again.
            told.checks = {each for each in due.checks if each in self._failing}
            told.told_at = self._clock.monotonic()

    def _not_taken(self, told: _Told, due: _Due, why: str) -> None:
        told.error, told.is_new = why, False
        now = self._clock.monotonic()
        told.test_not_before = now + TEST_AGAIN_AFTER
        if due.purpose != "test":
            wait = TRY_AGAIN_AFTER * 2 ** min(told.refusals, 10)
            told.not_before = now + min(wait, TRY_AGAIN_AT_MOST)
            told.refusals += 1
        logger.warning(
            "An emergency message was not taken",
            extra={"way": told.way.name, "event": due.message.event, "reason": why},
        )

    def _due(self, told: _Told) -> _Due | None:
        now = self._clock.monotonic()
        if self._settling:
            return None
        if self._outage is None:
            if told.outage is not None:
                return self._end_due(told, now)
            return self._test_due(told, now)
        if (
            self._admission.held
            or now < told.not_before
            or now - self._outage.began < TELL_AFTER + HEARD_WITHIN
        ):
            return None
        failing = self._failing_now()
        outage = self._outage
        about: dict[str, Any] = {
            "can_reach": outage.can_reach,
            "since": outage.since,
            "failing": failing,
            "now": self._clock.now(),
        }
        checks = frozenset(check.check_id for check in failing)
        if told.outage != outage.id:
            message = outage_message(
                self._sender(),
                why=outage.why,
                listed=self._settings.checks is not None,
                **about,
            )
            return _Due("outage", message, outage, checks)
        fresh = checks - told.checks
        if not fresh or now - told.told_at < MORE_EVERY:
            return None
        message = more_message(self._sender(), fresh=fresh, **about)
        return _Due("more", message, outage, checks)

    def _end_due(self, told: _Told, now: float) -> _Due | None:
        if now - self._ended > END_TRIED_FOR:
            told.outage = None
            return None
        if self._answered_at is None or now < told.not_before:
            return None
        at = self._clock.now()
        message = back_message(
            self._sender(),
            since=told.since or at,
            until=self._ended_at or at,
            admitted=not self._admission.held,
            can_alert=self._can_alert,
            failing=self._failing_now(),
            listed=self._settings.checks is not None,
            now=at,
        )
        return _Due("back", message)

    def _test_due(self, told: _Told, now: float) -> _Due | None:
        """A test, once the server answers: when these settings are new, when the last
        message was not taken, and once the days between tests are over."""
        if (
            self._answered_at is None
            or self._admission.held
            or now < told.test_not_before
        ):
            return None
        every, at = self._settings.test_every_days, self._clock.now()
        if not told.is_new and told.error is None:
            if not every:
                return None
            # A clock put back makes the last one lie ahead: then it is due too.
            age = at - (told.last_sent_at or self._started_at)
            if timedelta() <= age < timedelta(days=every):
                return None
        return _Due("test", trial_message(self._sender(), every_days=every, now=at))

    def _failing_now(self) -> list[Failing]:
        return sorted(self._failing.values(), key=lambda check: check.since)

    def _sender(self) -> Sender:
        name = self._config.get("agent_name") or self._config.get("agent_id") or "agent"
        return Sender(str(self._config.get("agent_id") or ""), plain(name))

    # ── What is kept across a restart ────────────────────────────────────────

    def _state(self) -> str:
        def when(at: datetime | None) -> str | None:
            return at.isoformat() if at else None

        return json.dumps(
            {
                "salt": self._salt.hex(),
                "settings": self._fingerprint,
                "outage": (
                    {"id": self._outage.id, "since": when(self._outage.since)}
                    if self._outage
                    else None
                ),
                "ways": {
                    told.way.name: {
                        "outage": told.outage,
                        "since": when(told.since),
                        "checks": sorted(told.checks),
                        "last_tried_at": when(told.last_tried_at),
                        "last_sent_at": when(told.last_sent_at),
                        "error": told.error,
                        "is_new": told.is_new,
                    }
                    for told in self._told
                },
            }
        )

    async def _save(self) -> None:
        state = self._state()
        if state == self._saved:
            return
        # Said once for each state that cannot be kept.
        self._saved = state
        # swallowed-exceptions: the watch goes on; after a restart it may repeat itself.
        try:
            await asyncio.to_thread(_write, self._path, state)
        except OSError:
            logger.warning("Cannot keep what the watch has told", exc_info=True)

    async def load(self) -> None:
        """Take up what an earlier run of the agent told, by these same settings."""
        # swallowed-exceptions: without it the watch starts anew, and may repeat itself.
        kept: Any = None
        try:
            kept = json.loads(await asyncio.to_thread(self._path.read_text))
        except FileNotFoundError:
            pass
        except OSError, ValueError:
            logger.warning("Cannot read what the watch has told", exc_info=True)
        # swallowed-exceptions: as above; a file somebody changed is not taken up.
        try:
            if kept is not None:
                self._salt = bytes.fromhex(kept["salt"])
            self._fingerprint = await asyncio.to_thread(
                self._settings.fingerprint, self._salt
            )
            if kept is not None and kept["settings"] == self._fingerprint:
                self._take_up(kept)
        except KeyError, TypeError, ValueError, AttributeError:
            logger.warning("What the watch has told is not readable", exc_info=True)
            self._fingerprint = await asyncio.to_thread(
                self._settings.fingerprint, self._salt
            )

    def _take_up(self, kept: dict[str, Any]) -> None:
        def at(text: Any) -> datetime | None:
            return datetime.fromisoformat(text) if text else None

        now = self._clock.monotonic()
        ways = cast(dict[str, dict[str, Any]], kept["ways"])
        for told in self._told:
            one = ways[told.way.name]
            told.outage, told.since = one["outage"], at(one["since"])
            told.checks = {str(each) for each in one["checks"]}
            told.told_at = now
            told.last_tried_at = at(one["last_tried_at"])
            told.last_sent_at = at(one["last_sent_at"])
            told.error, told.is_new = one["error"], bool(one["is_new"])
        self._ended, self._ended_at = now, self._clock.now()
        if outage := kept["outage"]:
            self._outage = _Outage(
                id=str(outage["id"]),
                since=at(outage["since"]) or self._started_at,
                began=now,
                can_reach=False,
                why=["it did not answer in time"],
            )

    # ── Its life ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Begin to watch."""
        if self._task is None:
            self._heard = self._clock.monotonic()
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        await self.load()
        logger.info(
            "Watching the server",
            extra={"ways": [told.way.name for told in self._told]},
        )
        while True:
            # swallowed-exceptions: a fault in one look must not end the watch.
            try:
                await self.look()
            except Exception:
                logger.exception("The server watch failed at a look")
            await asyncio.sleep(LOOK_EVERY)

    async def aclose(self) -> None:
        """Stop, telling nothing more."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
            await self._save()
        for told in self._told:
            await told.way.aclose()


def _write(path: Path, text: str) -> None:
    """Put `text` at `path`, whole or not at all."""
    path.parent.mkdir(parents=True, exist_ok=True)
    beside = path.with_suffix(".tmp")
    beside.write_text(text)
    os.replace(beside, path)
