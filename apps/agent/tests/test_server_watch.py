"""An agent that watches its server tells of an outage once, of what fails in it now and
then, and of its end once; and of nothing that is over within five minutes."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.agent import http_client
from app.agent.admission import Admission
from app.agent.emergency_message import Message
from app.agent.emergency_settings import EmergencySettings, WebhookSettings
from app.agent.emergency_ways import NotSentError, Way
from app.agent.heartbeat import HeartbeatSender
from app.agent.server_watch import BEAT_EVERY, STATE_FILE, ServerWatch

pytestmark = pytest.mark.unit

START = datetime(2026, 12, 31, 6, 0, tzinfo=UTC)
SETTINGS = EmergencySettings(webhook=WebhookSettings("https://hooks.example/x"))
# No test message in the way of what a test asks after.
QUIET = {"test_every_days": 0}

GOOD: dict[str, Any] = {"cannot_alert": []}
OLDER: dict[str, Any] = {"status": "ok"}
STARTING: dict[str, Any] = {"cannot_alert": None}
MUTE: dict[str, Any] = {"cannot_alert": ["alerts are not being decided"]}
DOWN = "down"
HANGS = "hangs"
REFUSES = "refuses"
type Server = dict[str, Any] | str


class Clock:
    def __init__(self) -> None:
        self.at = 1000.0

    def monotonic(self) -> float:
        return self.at

    def now(self) -> datetime:
        return START + timedelta(seconds=self.at - 1000.0)


class Mailbox(Way):
    """Takes what it is given, but for the times it refuses."""

    name = "webhook"

    def __init__(self, clock: Clock, name: str = "webhook") -> None:
        self.name = name
        self._clock = clock
        self.taken: list[tuple[float, Message]] = []
        self.tried: list[tuple[float, str, str]] = []
        self.refuses = False
        self.on_send: Callable[[], None] | None = None

    async def send(self, message: Message, message_id: str) -> None:
        self.tried.append((self._clock.at - 1000, message.event, message_id))
        if self.on_send is not None:
            self.on_send()
        if self.refuses:
            raise NotSentError("the mail server refused the login (SMTP 535)")
        self.taken.append((self._clock.at - 1000, message))

    async def aclose(self) -> None:
        return None

    @property
    def got(self) -> list[tuple[float, Message]]:
        """What it took, but for test messages."""
        return [each for each in self.taken if each[1].event != "test"]

    def events(self) -> list[str]:
        return [message.event for _, message in self.got]


class Check:
    def __init__(self, check_id: str, name: str) -> None:
        self.check_id, self.name = check_id, name


class Agent:
    """The agent as the watch sees it: its heartbeats, and time going by."""

    def __init__(
        self,
        tmp_path: Path,
        clock: Clock | None = None,
        ways: list[Mailbox] | None = None,
        **settings: Any,
    ) -> None:
        self.clock = clock or Clock()
        self.ways = ways or [Mailbox(self.clock)]
        self.admission = Admission()
        self.watch = ServerWatch(
            EmergencySettings(**(vars(SETTINGS) | QUIET | settings)),
            {
                "agent_id": "a1",
                "agent_name": "store",
                "report_storage_path": str(tmp_path),
            },
            self.admission,
            clock=self.clock,
            ways=self.ways,
        )
        self.next_beat = self.clock.at + 5

    @property
    def box(self) -> Mailbox:
        return self.ways[0]

    def _beat(self, server: Server) -> None:
        if server == HANGS:
            self.next_beat = float("inf")
            return
        if server == DOWN:
            self.watch.missed(self.clock.at, "no connection to it could be made")
        elif server == REFUSES:
            self.watch.refused()
        else:
            assert isinstance(server, dict)
            self.watch.answered(server)
        # It measures for 5 s before each.
        self.next_beat = self.clock.at + self.watch.next_beat_within() + 5

    async def live(self, seconds: float, server: Server) -> None:
        until = self.clock.at + seconds
        if server != HANGS and self.next_beat == float("inf"):
            self.next_beat = self.clock.at
        while self.clock.at < until:
            if self.clock.at >= self.next_beat:
                self._beat(server)
            await self.watch.look()
            self.clock.at += 5

    def result(self, name: str, ok: bool, **over: Any) -> None:
        self.watch.saw(
            {
                "check_id": name,
                "display_name": name,
                "check_type": "http",
                "target": "https://user:hunter2@shop.example/cart?key=abc",
                "timestamp": self.clock.now().timestamp(),
                "success": ok,
                **({} if ok else {"error": "timed out"}),
                **over,
            }
        )


async def test_an_outage_is_told_once_with_what_fails_and_its_end_once(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    await agent.live(600, GOOD)
    agent.result("Shop", False)
    agent.result("Mail", True)
    await agent.live(3 * 3600, DOWN)
    assert agent.box.events() == ["server_unreachable"]
    at, message = agent.box.got[-1]
    # From the first heartbeat that failed, at most 65 s in, and after five minutes.
    assert 600 + 300 <= at <= 600 + 65 + 300 + 35
    assert "store cannot reach LuxSwirl, since 2026-12-31 06:0" in message.subject
    assert "no connection to it could be made" in message.text
    assert (
        "Shop (http, shop.example): timed out, since 2026-12-31 06:10" in message.text
    )
    assert "Mail" not in message.text
    assert "hunter2" not in json.dumps(message.fields)
    assert [c["check_name"] for c in message.fields["failing_checks"]] == ["Shop"]

    await agent.live(3600, GOOD)
    assert agent.box.events() == ["server_unreachable", "server_back"]
    back = agent.box.got[-1][1]
    assert back.fields["is_recovery"] is True
    assert "says that it can send alerts" in back.text


async def test_a_server_that_says_it_cannot_alert_is_told_of_with_its_reasons(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    await agent.live(300, GOOD)
    await agent.live(280, MUTE)
    assert agent.box.events() == []
    await agent.live(300, MUTE)
    assert agent.box.events() == ["server_cannot_alert"]
    assert "alerts are not being decided" in agent.box.got[0][1].text
    await agent.live(120, GOOD)
    assert agent.box.events() == ["server_cannot_alert", "server_back"]


async def test_the_two_troubles_in_turn_are_one_outage(tmp_path: Path) -> None:
    """In a stall some heartbeats get through, with the word that nobody is told."""
    agent = Agent(tmp_path)
    await agent.live(120, GOOD)
    for _ in range(8):
        await agent.live(100, DOWN)
        await agent.live(100, MUTE)
    assert len(agent.box.events()) == 1
    await agent.live(120, GOOD)
    assert agent.box.events()[1:] == ["server_back"]


async def test_an_older_server_that_says_nothing_of_its_alerts_is_good(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    await agent.live(3600, OLDER)
    assert agent.box.events() == []
    await agent.live(600, DOWN)
    await agent.live(120, OLDER)
    assert agent.box.events() == ["server_unreachable", "server_back"]
    assert "can send alerts" not in agent.box.got[-1][1].text


@pytest.mark.parametrize("phase", range(0, 70, 5))
async def test_a_server_away_for_under_five_minutes_tells_nobody(
    tmp_path: Path, phase: int
) -> None:
    """Whenever between two heartbeats it goes, and with a slow start after it."""
    agent = Agent(tmp_path)
    await agent.live(300 + phase, GOOD)
    await agent.live(295, DOWN)
    await agent.live(120, STARTING)
    await agent.live(900, GOOD)
    assert agent.box.events() == []


async def test_random_outages_are_told_by_their_length(tmp_path: Path) -> None:
    rng = random.Random(754)
    agent = Agent(tmp_path)
    await agent.live(120, GOOD)
    for _ in range(60):
        length = rng.choice([rng.randrange(5, 296, 5), rng.randrange(400, 4000, 5)])
        before = len(agent.box.events())
        trouble: Server = rng.choice([DOWN, MUTE])
        await agent.live(length, trouble)
        await agent.live(rng.randrange(70, 400, 5), GOOD)
        told = agent.box.events()[before:]
        assert len(told) == (0 if length < 300 else 2), (length, told)


async def test_a_heartbeat_that_never_ends_is_no_contact(tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    await agent.live(120, GOOD)
    await agent.live(600, HANGS)
    assert agent.box.events() == ["server_unreachable"]
    assert "did not answer in time" in agent.box.got[0][1].text


async def test_what_fails_later_is_told_together_and_half_an_hour_apart(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    agent.result("Shop", False)
    await agent.live(60, GOOD)
    await agent.live(600, DOWN)
    told_at = agent.box.got[0][0]
    agent.result("Mail", False)
    await agent.live(300, DOWN)
    agent.result("Bank", False)
    await agent.live(3600, DOWN)
    assert agent.box.events() == ["server_unreachable", "more_checks_failing"]
    at, more = agent.box.got[1]
    assert 1800 <= at - told_at <= 1810
    new = [c["check_name"] for c in more.fields["failing_checks"] if c["is_new"]]
    assert sorted(new) == ["Bank", "Mail"]
    assert "Still failing:\n- Shop" in more.text
    assert more.subject == "[LuxSwirl] 2 more checks failing at store"


async def test_one_that_passed_and_fails_again_is_news(tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    agent.result("Shop", False)
    await agent.live(700, DOWN)
    agent.result("Shop", True)
    await agent.live(3600, DOWN)
    assert agent.box.events() == ["server_unreachable"]
    agent.result("Shop", False)
    await agent.live(10, DOWN)
    assert agent.box.events() == ["server_unreachable", "more_checks_failing"]


async def test_what_is_not_taken_is_tried_again_further_and_further_apart(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    agent.box.refuses = True
    await agent.live(3 * 3600, DOWN)
    tries = [at for at, _, _ in agent.box.tried]
    gaps = [b - a for a, b in zip(tries, tries[1:], strict=False)]
    assert gaps[:5] == [30, 60, 120, 240, 480]
    assert set(gaps[5:]) == {900}
    # One message, however often it is tried.
    assert len({message_id for _, _, message_id in agent.box.tried}) == 1
    agent.box.refuses = False
    await agent.live(900, DOWN)
    assert agent.box.events() == ["server_unreachable"]


async def test_what_was_never_told_is_dropped_once_contact_is_back(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    agent.box.refuses = True
    await agent.live(1800, DOWN)
    assert agent.box.tried
    agent.watch.answered(STARTING)
    agent.box.refuses = False
    await agent.live(120, STARTING)
    await agent.live(1800, GOOD)
    assert agent.box.events() == []


async def test_each_way_is_told_by_itself(tmp_path: Path) -> None:
    clock = Clock()
    mail, hook = Mailbox(clock, "email"), Mailbox(clock)
    agent = Agent(tmp_path, clock, [mail, hook])
    mail.refuses = True
    await agent.live(900, DOWN)
    assert (mail.events(), hook.events()) == ([], ["server_unreachable"])
    mail.refuses = False
    await agent.live(900, DOWN)
    assert (mail.events(), len(hook.events())) == (["server_unreachable"], 1)
    mail.refuses = True
    await agent.live(120, GOOD)
    mail.refuses = False
    await agent.live(120, GOOD)
    assert mail.events() == hook.events() == ["server_unreachable", "server_back"]


async def test_the_end_waits_until_the_server_knows_that_it_can_alert(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    await agent.live(700, DOWN)
    await agent.live(100, STARTING)
    assert agent.box.events() == ["server_unreachable"]
    await agent.live(400, MUTE)
    assert agent.box.events() == ["server_unreachable"]
    await agent.live(70, GOOD)
    assert agent.box.events() == ["server_unreachable", "server_back"]


async def test_a_server_that_starts_again_and_again_is_told_of(tmp_path: Path) -> None:
    """Up for 100 s each time, never able to say that it can alert, away for 200 s."""
    agent = Agent(tmp_path)
    await agent.live(300, GOOD)
    for _ in range(12):
        await agent.live(200, DOWN)
        await agent.live(100, STARTING)
    assert agent.box.events() == ["server_unreachable"]


async def test_no_way_is_told_late_while_the_server_starts(tmp_path: Path) -> None:
    """One way was told of the outage and the other was not: the end waits, and so
    does the beginning."""
    clock = Clock()
    mail, hook = Mailbox(clock, "email"), Mailbox(clock)
    agent = Agent(tmp_path, clock, [mail, hook])
    mail.refuses = True
    await agent.live(700, DOWN)
    agent.watch.answered(STARTING)
    mail.refuses = False
    agent.result("Shop", False)
    clock.at += 3600
    await agent.live(100, STARTING)
    await agent.live(100, GOOD)
    assert mail.events() == []
    assert hook.events() == ["server_unreachable", "server_back"]


async def test_contact_that_returns_as_the_message_goes_is_told_after_it(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)

    def back() -> None:
        agent.watch.answered(GOOD)
        agent.box.on_send = None

    agent.box.on_send = back
    await agent.live(700, DOWN)
    assert agent.box.events()[:2] == ["server_unreachable", "server_back"]


# ── A restart of the agent ───────────────────────────────────────────────────


async def _restart(agent: Agent, tmp_path: Path, **settings: Any) -> Agent:
    await agent.watch.aclose()
    again = Agent(tmp_path, agent.clock, agent.ways, **settings)
    await again.watch.load()
    return again


async def test_one_restarted_in_an_outage_does_not_tell_it_twice(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    await agent.watch.load()
    agent.result("Shop", False)
    await agent.live(700, DOWN)
    agent = await _restart(agent, tmp_path)
    agent.result("Shop", False)
    await agent.live(3600, DOWN)
    assert agent.box.events() == ["server_unreachable"]
    agent.result("Mail", False)
    await agent.live(10, DOWN)
    assert agent.box.events() == ["server_unreachable", "more_checks_failing"]
    agent = await _restart(agent, tmp_path)
    await agent.live(120, GOOD)
    assert agent.box.events()[2:] == ["server_back"]


async def test_one_restarted_before_it_told_waits_again_and_says_since_when(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    await agent.watch.load()
    await agent.live(120, GOOD)
    await agent.live(240, DOWN)
    agent = await _restart(agent, tmp_path)
    restarted = agent.clock.at - 1000
    await agent.live(700, DOWN)
    assert agent.box.events() == ["server_unreachable"]
    at, message = agent.box.got[0]
    assert at - restarted >= 300
    assert "since 2026-12-31 06:01" in message.subject


async def test_one_that_was_off_itself_takes_that_for_no_outage(
    tmp_path: Path,
) -> None:
    """After a power cut the agent is up before the server."""
    agent = Agent(tmp_path)
    await agent.watch.load()
    await agent.live(120, GOOD)
    agent.clock.at += 2 * 86400
    agent = await _restart(agent, tmp_path)
    await agent.live(200, DOWN)
    await agent.live(600, GOOD)
    assert agent.box.events() == []


async def test_an_end_nobody_took_is_not_told_before_a_first_answer(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    await agent.watch.load()
    await agent.live(700, DOWN)
    agent.box.refuses = True
    await agent.live(70, GOOD)
    agent.box.refuses = False
    agent = await _restart(agent, tmp_path)
    await agent.live(100, DOWN)
    assert agent.box.events() == ["server_unreachable"]
    await agent.live(100, GOOD)
    assert agent.box.events() == ["server_unreachable", "server_back"]


@pytest.mark.parametrize("kept", ["", "[]", "{", '{"salt": "zz"}', '{"salt": 3}'])
async def test_a_kept_file_that_cannot_be_read_starts_anew(
    tmp_path: Path, kept: str
) -> None:
    (tmp_path / STATE_FILE).write_text(kept)
    agent = Agent(tmp_path)
    await agent.watch.load()
    await agent.live(700, DOWN)
    assert agent.box.events() == ["server_unreachable"]


async def test_a_directory_that_takes_no_file_costs_no_message(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "file"
    blocked.write_text("")
    agent = Agent(blocked)
    await agent.watch.load()
    await agent.live(700, DOWN)
    assert agent.box.events() == ["server_unreachable"]
    assert "Cannot keep what the watch has told" in caplog.text


async def test_the_kept_file_holds_no_address_and_no_secret(tmp_path: Path) -> None:
    agent = Agent(tmp_path, webhook=WebhookSettings("https://hooks.example/zq7", "s3c"))
    await agent.watch.load()
    await agent.live(700, DOWN)
    kept = (tmp_path / STATE_FILE).read_text()
    assert "zq7" not in kept
    assert "s3c" not in kept


# ── Tests of the way out ─────────────────────────────────────────────────────


async def test_new_settings_are_tried_at_the_first_answer_and_then_weekly(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path, test_every_days=7)
    await agent.watch.load()
    await agent.live(60, DOWN)
    assert agent.box.tried == []
    await agent.live(120, GOOD)
    assert [message.event for _, message in agent.box.taken] == ["test"]
    agent = await _restart(agent, tmp_path, test_every_days=7)
    await agent.live(120, GOOD)
    assert len(agent.box.taken) == 1
    agent.clock.at += 7 * 86400
    agent.watch.answered(GOOD)
    await agent.live(120, GOOD)
    assert [message.event for _, message in agent.box.taken] == ["test", "test"]
    figures = agent.watch.figures()["ways"][0]
    assert figures["error"] is None
    assert figures["last_sent_at"].startswith("2027-01-07")


async def test_other_settings_are_tried_anew(tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    await agent.watch.load()
    await agent.live(60, GOOD)
    other = WebhookSettings("https://hooks.example/x", "a new secret")
    agent = await _restart(agent, tmp_path, webhook=other)
    await agent.live(60, GOOD)
    assert len(agent.box.taken) == 2


async def test_a_test_that_failed_is_said_and_tried_hourly_and_at_a_restart(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    await agent.watch.load()
    agent.box.refuses = True
    await agent.live(3500, GOOD)
    assert len(agent.box.tried) == 1
    [figures] = agent.watch.figures()["ways"]
    assert figures["error"] == "the mail server refused the login (SMTP 535)"
    assert figures["last_sent_at"] is None
    await agent.live(300, GOOD)
    assert len(agent.box.tried) == 2
    agent.box.refuses = False
    agent = await _restart(agent, tmp_path)
    await agent.live(60, GOOD)
    assert [message.event for _, message in agent.box.taken] == ["test"]
    assert agent.watch.figures()["ways"][0]["error"] is None


# ── Who watches, and what is named ───────────────────────────────────────────


async def test_an_agent_the_server_holds_out_watches_nothing(tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    await agent.live(60, GOOD)
    agent.admission.hold("disabled")
    before = len(agent.box.tried)
    await agent.live(120, REFUSES)
    await agent.live(3600, DOWN)
    assert len(agent.box.tried) == before


async def test_one_held_out_in_an_outage_still_tells_its_end(tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    await agent.live(700, DOWN)
    agent.admission.hold("disabled")
    await agent.live(60, REFUSES)
    assert agent.box.events() == ["server_unreachable", "server_back"]
    assert "does not admit it" in agent.box.got[-1][1].text


async def test_listed_checks_alone_are_named_and_the_outage_is_told_without(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path, checks=frozenset({"Shop"}))
    agent.result("Mail", False)
    await agent.live(700, DOWN)
    assert agent.box.events() == ["server_unreachable"]
    assert (
        "None of the checks it is told to name fails now." in agent.box.got[0][1].text
    )
    agent.result("Shop", False)
    await agent.live(1800, DOWN)
    assert agent.box.got[-1][1].fields["failing_count"] == 1


async def test_a_check_the_agent_no_longer_runs_is_forgotten(tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    agent.result("Shop", False)
    agent.result("Mail", False)
    agent.watch.runs([Check("Mail", "Mail")])
    await agent.live(700, DOWN)
    named = agent.box.got[0][1].fields["failing_checks"]
    assert [check["check_name"] for check in named] == ["Mail"]


def test_a_listed_name_no_check_has_is_said_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    agent = Agent(tmp_path, checks=frozenset({"Shop", "Mial"}))
    for _ in range(2):
        agent.watch.runs([Check("1", "Shop"), Check("2", "Mail")])
    said = [r for r in caplog.records if getattr(r, "check_names", None) == ["Mial"]]
    assert len(said) == 1


async def test_an_older_result_that_comes_late_changes_nothing(tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    late = agent.clock.now().timestamp()
    agent.clock.at += 60
    agent.result("Shop", True)
    agent.result("Shop", False, timestamp=late)
    await agent.live(700, DOWN)
    assert agent.box.got[0][1].fields["failing_checks"] == []


# ── The heartbeat ────────────────────────────────────────────────────────────


class _Heard:
    """What the watch is told of each heartbeat."""

    def __init__(self) -> None:
        self.said: list[Any] = []

    def clock(self) -> float:
        return 5.0

    def answered(self, answer: dict[str, Any]) -> None:
        self.said.append(answer)

    def refused(self) -> None:
        self.said.append("refused")

    def missed(self, began: float, why: str) -> None:
        assert began == 5.0
        self.said.append(why)


type Reply = httpx.Response | Exception


@pytest.mark.parametrize(
    ("reply", "said"),
    [
        (httpx.Response(200, json={"data": GOOD}), GOOD),
        (httpx.Response(200, text="<html>"), "its answer could not be read"),
        (httpx.Response(500), "it answered HTTP 500"),
        (httpx.Response(502), "it answered HTTP 502"),
        # A gateway's, not the server's.
        (httpx.Response(401), "it answered HTTP 401"),
        (httpx.Response(403, headers={"X-LuxSwirl-Refused": "refused"}), "refused"),
        (
            httpx.Response(404, headers={"X-LuxSwirl-Refused": "agent-unknown"}),
            "refused",
        ),
        (httpx.ConnectError("no"), "no connection to it could be made"),
        (httpx.ConnectTimeout("no"), "no connection to it could be made"),
        (httpx.ReadTimeout("no"), "it did not answer in time"),
        (httpx.RemoteProtocolError("no"), "the connection to it was lost"),
    ],
)
async def test_what_each_answer_says_of_the_server(reply: Reply, said: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(reply, Exception):
            raise reply
        return reply

    heard = await _one_heartbeat(handler, fails=isinstance(reply, Exception))
    assert heard == [said]


async def test_a_heartbeat_that_trickles_is_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.agent.heartbeat.HEARTBEAT_SECONDS", 0.2)

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError

    heard = await _one_heartbeat(handler, fails=True)
    assert heard == ["it did not answer in time"]


async def _one_heartbeat(handler: Any, *, fails: bool) -> list[Any]:
    sender = HeartbeatSender(
        config={"agent_id": "a1", "server_url": "https://s.example"},
        metrics={},
        reporter=None,
        job_processor=None,
        credentials=None,
        process=None,
        on_config_reload=None,
        on_agent_approved=None,
    )
    heard: Any = _Heard()
    sender.watch = heard
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    try:
        if fails:
            with pytest.raises(httpx.RequestError):
                await sender._send_watched("https://s.example/hb", {}, {})
        else:
            await sender._send_watched("https://s.example/hb", {}, {})
    finally:
        await http_client.aclose_all()
    said: list[Any] = heard.said
    return said


async def test_a_watching_agent_beats_each_minute_whatever_its_interval(
    tmp_path: Path,
) -> None:
    agent = Agent(tmp_path)
    assert agent.watch.next_beat_within() == BEAT_EVERY == 60
    agent.watch.missed(agent.clock.at, "x")
    assert agent.watch.next_beat_within() == 10
    agent.watch.answered(MUTE)
    assert agent.watch.next_beat_within() == 60


async def test_a_fault_in_one_look_does_not_end_the_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("app.agent.server_watch.LOOK_EVERY", 0.001)
    agent = Agent(tmp_path)
    looks = 0

    async def look() -> None:
        nonlocal looks
        looks += 1
        raise RuntimeError("no")

    monkeypatch.setattr(agent.watch, "look", look)
    caplog.set_level(logging.ERROR)
    agent.watch.start()
    for _ in range(500):
        if looks > 2:
            break
        await asyncio.sleep(0.01)
    await agent.watch.aclose()
    assert looks > 2
