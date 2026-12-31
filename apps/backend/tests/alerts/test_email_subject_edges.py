"""An alert email's subject where it is easily wrong: a check several agents run, a
resend or a recovery while the check is down, a character of several parts, a row
an older release queued."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.crud.check_result_crud import CheckResultCRUD
from app.models.notification_log_model import NotificationLog
from app.notifications.news import shortened
from app.schemas.check_result_schema import (
    AgentReportRequest,
    CheckResultCreate,
    ReportDelivery,
)
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_inbox import (
    NAME,
    OVER,
    STATUS,
    TARGET,
    Inbox,
    body,
    certificate,
    header,
    inbox,
    read,
)
from fixtures.alert_scene import make_scene
from fixtures.mail import MailServer, listening
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def by(box: Inbox, who: int, minute: int, ok: bool, **result: Any) -> None:
    """A result of the agent `who`, decided and mailed."""
    check = box.scene.check
    answer = await CheckResultCoreService.process_agent_report(
        box.scene.db,
        AgentReportRequest(
            agent_id=box.scene.agents[who].id,
            checks=[
                CheckResultCreate(
                    timestamp=box.start + timedelta(minutes=minute),
                    success=ok,
                    check_id=str(check.id),
                    display_name=check.display_name,
                    check_type=check.check_type,
                    target=check.target,
                    **result,
                )
            ],
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == 1, answer
    await deliver_in(box.scene.db)


@asynccontextmanager
async def two_agents(
    db: AsyncSession, trigger: str, config: dict[str, Any], **alert: Any
) -> AsyncIterator[Inbox]:
    """`inbox`, for a check two agents run."""
    scene = await make_scene(
        db,
        agents=2,
        mode="replicate",
        alert={
            "trigger_type": trigger,
            "trigger_config": config,
            "notify_on_recovery": True,
            **alert,
        },
        display_name=NAME,
        check_type="http",
        target=TARGET,
    )
    server = MailServer()
    async with listening(server) as port:
        scene.provider.provider_type = "email"
        scene.provider.config = {
            "hostname": "127.0.0.1",
            "port": port,
            "security": "none",
            "from_email": "from@example.test",
            "to_email": "team@example.test",
        }
        await db.flush()
        yield Inbox(scene, server)


# ── A resend while the check is down ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("newest", "word"),
    [
        ({"ok": True, "latency_ms": 4100}, "SLOW"),  # control
        ({"ok": False, "latency_ms": 4100, "error": "HTTP 503"}, "DOWN"),  # control
        ({"ok": False, "error": "Connection refused"}, "DOWN"),
    ],
)
async def test_a_resend_is_true_of_the_newest_result(
    db: AsyncSession, newest: dict[str, Any], word: str
) -> None:
    async with inbox(
        db, "threshold", OVER, alert={"resend_interval_minutes": 5}
    ) as box:
        await box.report(0, True, latency_ms=2300)
        await box.scene.age_log(10)
        await box.report(1, **newest)

    assert len(box.subjects) == 2
    assert f" {word}: " in box.subjects[1], box.subjects


# ── No latency is OK while the check is down ─────────────────────────────────


@pytest.mark.parametrize("other_ok", [True, False])
async def test_latency_is_not_ok_while_another_agent_is_down(
    db: AsyncSession, other_ok: bool
) -> None:
    async with two_agents(db, "threshold", OVER) as box:
        await by(box, 1, 0, True, latency_ms=50)
        await by(box, 0, 1, True, latency_ms=2300)
        if not other_ok:
            await by(box, 1, 2, False, error="Connection refused")
        await by(box, 0, 3, True, latency_ms=120)

    assert box.subjects[0] == f"⚠️ SLOW: {NAME} - 2,300 ms"
    last = f"✅ LATENCY OK: {NAME} - 120 ms" if other_ok else f"🔴 DOWN: {NAME}"
    assert box.subjects[1:] == [last]
    # The message agrees with it, though it tells of the latency's own result.
    message = read(box.server.messages[1])
    assert header(message)[1] == f"{'✅ LATENCY OK' if other_ok else '🔴 DOWN'} {NAME}"
    assert (f"Status: {'✅ UP' if other_ok else '🔴 DOWN'}") in body(message, "plain")


@pytest.mark.parametrize("ok", [True, False])
async def test_latency_is_not_ok_on_a_failure_after_the_limit_was_raised(
    db: AsyncSession, ok: bool
) -> None:
    async with inbox(db, "threshold", OVER) as box:
        await box.report(0, True, latency_ms=2300)
        box.scene.alert.trigger_config = {**OVER, "value": 5000}
        await db.flush()
        if ok:
            await box.report(1, True, latency_ms=2400)
        else:
            await box.report(1, False, error="Connection refused")

    good = [s for s in box.subjects if s.startswith("✅")]
    assert good == ([f"✅ LATENCY OK: {NAME} - 2,400 ms"] if ok else [])


# ── A certificate still expiring where another agent sees it ─────────────────


@pytest.mark.parametrize("both", [True, False])
async def test_a_certificate_is_not_ok_while_an_agent_sees_the_old_one(
    db: AsyncSession, both: bool
) -> None:
    async with two_agents(db, "ssl_cert_expiry", {"days_thresholds": [30]}) as box:
        await by(box, 0, 0, True, metrics=certificate(5))
        if both:
            await by(box, 0, 1, True, metrics=certificate(90))
        await by(box, 1, 2, True, metrics=certificate(90))

    good = f"✅ CERTIFICATE OK: {NAME} - expires in 90 days"
    assert box.subjects[1:] == ([good] if both else [])


@pytest.mark.parametrize(
    "newest",
    [
        # Expired: the handshake is refused, and the agent has no certificate to send.
        {
            "ok": False,
            "error": "certificate has expired",
            "error_type": "connection_error",
            "error_kind": "tls_error",
        },
        # A success whose certificate read ran out of time.
        {"ok": True, "metrics": {"response": {"status_code": 200}}},
    ],
)
async def test_a_certificate_an_agent_could_not_read_is_not_ok(
    db: AsyncSession, newest: dict[str, Any]
) -> None:
    async with two_agents(db, "ssl_cert_expiry", {"days_thresholds": [30]}) as box:
        await by(box, 0, 0, True, metrics=certificate(2))
        await by(box, 0, 1, **newest)
        await by(box, 1, 2, True, metrics=certificate(90))

    assert box.subjects == [f"⚠️ CERTIFICATE: {NAME} - expires in 2 days"]


async def test_an_agent_gone_silent_hides_no_later_warning(db: AsyncSession) -> None:
    """The agent that saw the old certificate stopped: the renewal is told, OK, and
    the next certificate to expire is warned of."""
    async with two_agents(db, "ssl_cert_expiry", {"days_thresholds": [30]}) as box:
        await by(box, 0, 0, True, metrics=certificate(25))
        await by(box, 1, 10, True, metrics=certificate(90))
        await by(box, 1, 11, True, metrics=certificate(29))

    assert [subject.split(":")[0] for subject in box.subjects] == [
        "⚠️ CERTIFICATE",
        "✅ CERTIFICATE OK",
        "⚠️ CERTIFICATE",
    ]


@pytest.mark.parametrize(("failed_at", "down"), [(18, True), (0, False)])
async def test_only_a_recent_failure_of_another_agent_is_down(
    db: AsyncSession, failed_at: int, down: bool
) -> None:
    """As the check's own pages read it: one that failed and then fell silent says
    nothing of the check now."""
    async with two_agents(db, "threshold", OVER) as box:
        await by(box, 1, failed_at, False, error="refused")
        await by(box, 0, 19, True, latency_ms=2300)

    assert box.subjects == [
        f"🔴 DOWN: {NAME}" if down else f"⚠️ SLOW: {NAME} - 2,300 ms"
    ]


async def test_up_waits_for_every_agent(db: AsyncSession) -> None:
    """A control: the status alert's own word is the check's."""
    async with two_agents(db, "status_change", STATUS) as box:
        await by(box, 0, 0, False, error="one")
        await by(box, 1, 1, False, error="two")
        await by(box, 0, 2, True)
        assert not [s for s in box.subjects if "UP" in s]
        await by(box, 1, 3, True)
    assert box.subjects[-1] == f"✅ UP: {NAME}"


async def measured(
    box: Inbox,
    who: int,
    ago: float,
    ok: bool,
    *,
    clock: float = 0,
    delivery: ReportDelivery | None = None,
    **result: Any,
) -> None:
    """A result agent `who` measured `ago` seconds ago, by a clock `clock` seconds
    off (negative: slow), sent as the agent sends it: with its own clock's time, and
    what it says of when its results were due (`delivery`)."""
    check = box.scene.check
    off = timedelta(seconds=clock)
    now = utc_now()
    answer = await CheckResultCoreService.process_agent_report(
        box.scene.db,
        AgentReportRequest(
            agent_id=box.scene.agents[who].id,
            timestamp=now + off,
            delivery=delivery,
            checks=[
                CheckResultCreate(
                    timestamp=now - timedelta(seconds=ago) + off,
                    success=ok,
                    check_id=str(check.id),
                    display_name=check.display_name,
                    check_type=check.check_type,
                    target=check.target,
                    **result,
                )
            ],
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == 1, answer
    await deliver_in(box.scene.db)


async def page_says_up(box: Inbox) -> bool:
    """The check's health as its pages, the admin API and a parent's outage read it."""
    db, check = box.scene.db, box.scene.check
    await db.flush()
    current = await CheckResultCRUD.get_current_results_batch(
        db,
        [check.id],
        placement=await AgentAssignmentCoreService.placement(db, [check.id]),
    )
    return bool(current[check.id].success)


# ── A stopped agent whose last failure had a latency ─────────────────────────


@pytest.mark.parametrize("latency", [None, 4100])  # None: control
async def test_a_stopped_agent_s_slow_failure_is_not_down_now(
    db: AsyncSession, latency: int | None
) -> None:
    """Agent 1 answered HTTP 503 and was stopped 15 minutes ago; agent 0 is slow."""
    async with two_agents(db, "threshold", OVER, resend_interval_minutes=5) as box:
        await measured(box, 1, 900, False, latency_ms=latency, error="HTTP 503")
        await box.scene.age_log(10)
        await measured(box, 0, 5, True, latency_ms=2300)
        assert await page_says_up(box)

    assert " SLOW: " in box.subjects[-1], box.subjects


# ── An agent whose clock is slow ─────────────────────────────────────────────


@pytest.mark.parametrize("clock", [0, -600])  # 0: control
async def test_a_slow_clock_s_failure_is_down_on_a_breach(
    db: AsyncSession, clock: int
) -> None:
    async with two_agents(db, "threshold", OVER) as box:
        await measured(box, 1, 20, False, clock=clock, error="Connection refused")
        await measured(box, 0, 5, True, latency_ms=2300)
        assert not await page_says_up(box)

    assert box.subjects == [f"🔴 DOWN: {NAME}"]


@pytest.mark.parametrize("clock", [0, -600])  # 0: control
async def test_latency_is_not_ok_while_a_slow_clock_s_agent_is_down(
    db: AsyncSession, clock: int
) -> None:
    async with two_agents(db, "threshold", OVER) as box:
        await measured(box, 1, 50, True, clock=clock, latency_ms=50)
        await measured(box, 0, 40, True, latency_ms=2300)
        await measured(box, 1, 20, False, clock=clock, error="Connection refused")
        await measured(box, 0, 5, True, latency_ms=120)
        assert not await page_says_up(box)

    assert box.subjects[-1] == f"🔴 DOWN: {NAME}", box.subjects


@pytest.mark.parametrize("clock", [0, -600])  # 0: control
async def test_a_certificate_is_not_ok_while_a_slow_clock_s_agent_sees_the_old_one(
    db: AsyncSession, clock: int
) -> None:
    async with two_agents(db, "ssl_cert_expiry", {"days_thresholds": [30]}) as box:
        await measured(box, 1, 20, True, clock=clock, metrics=certificate(5))
        await measured(box, 0, 5, True, metrics=certificate(90))

    assert box.subjects[-1].startswith("⚠️ CERTIFICATE: "), box.subjects


# ── An agent that was cut off, its stored results still to come ──────────────

MORE = ReportDelivery(stored_left=True)
STORED = ReportDelivery(stored=True, stored_left=False)


async def test_a_certificate_is_not_ok_while_a_cut_off_agent_s_results_wait(
    db: AsyncSession,
) -> None:
    """Agent 1 last said the old certificate, and is sending what it stored."""
    async with two_agents(db, "ssl_cert_expiry", {"days_thresholds": [30]}) as box:
        await measured(box, 1, 40, True, metrics=certificate(5))
        await measured(box, 1, 20, True, delivery=MORE, metrics=certificate(5))
        await measured(box, 0, 5, True, metrics=certificate(90))

    assert box.subjects[-1].startswith("⚠️ CERTIFICATE: "), box.subjects


async def test_an_end_found_in_a_cut_and_the_outage_after_it_each_say_their_news(
    db: AsyncSession,
) -> None:
    """DOWN is told, the link goes, the check comes back and fails again: the stored
    results arrive after the newest one."""
    async with inbox(db, "status_change", STATUS) as box:
        await measured(box, 0, 300, False, error="Connection refused")
        await measured(box, 0, 5, False, delivery=MORE, error="Connection timeout")
        assert box.subjects == [f"🔴 DOWN: {NAME} - Connection refused"]
        await measured(box, 0, 150, True, delivery=STORED, latency_ms=50)

    assert box.subjects == [
        f"🔴 DOWN: {NAME} - Connection refused",
        f"✅ UP: {NAME}",
        f"🔴 DOWN: {NAME} - Connection timeout",
    ]


# ── An agent whose clock is fast, its results still stored ───────────────────


@pytest.mark.parametrize("clock", [0, 270])  # 0: control
async def test_a_fast_clock_makes_no_other_agent_silent(
    db: AsyncSession, clock: int
) -> None:
    async with two_agents(db, "threshold", OVER) as box:
        await measured(box, 1, 20, False, error="Connection refused")
        await measured(box, 0, 5, True, clock=clock, latency_ms=2300)
        assert not await page_says_up(box)

    assert box.subjects == [f"🔴 DOWN: {NAME}"]


@pytest.mark.parametrize("latency", [None, 4100])  # None: control
async def test_an_alert_s_first_mail_is_not_down_for_a_stopped_agent(
    db: AsyncSession, latency: int | None
) -> None:
    """The alert is switched on after agent 1 failed and was stopped: its first
    mail is about a check whose only live agent is well, or a little slow."""
    async with two_agents(db, "threshold", OVER) as box:
        box.scene.alert.is_enabled = False
        await db.flush()
        await measured(box, 1, 3600, False, latency_ms=latency, error="HTTP 503")
        assert not box.subjects
        box.scene.alert.is_enabled = True
        await db.flush()
        await measured(box, 0, 5, True, latency_ms=2300 if latency is None else 50)
        assert await page_says_up(box)

    assert len(box.subjects) == 1
    assert "DOWN" not in box.subjects[0], box.subjects


@pytest.mark.parametrize("clock", [0, -600])  # 0: control
async def test_a_slow_clock_does_not_bring_a_stopped_agent_s_failure_back(
    db: AsyncSession, clock: int
) -> None:
    """Agent 1 failed 12 minutes ago and stopped; agent 0, slow, finds a latency."""
    async with two_agents(db, "threshold", OVER) as box:
        await measured(box, 1, 720, False, error="Connection refused")
        await measured(box, 0, 5, True, clock=clock, latency_ms=2300)
        assert await page_says_up(box)

    assert box.subjects == [f"⚠️ SLOW: {NAME} - 2,300 ms"]


# ── The cut ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("before", ["", "x"])
@pytest.mark.parametrize(
    "letter",
    [
        "e\u0301",  # control
        "👍🏽",  # control
        "🇩🇪",
        "กำ",
        "ｶﾞ",
        "क्ष",
        "\u1112\u1161\u11ab",
        "🏴\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f",
    ],
)
def test_the_cut_leaves_whole_characters(letter: str, before: str) -> None:
    kept = shortened(before + letter * 60).removesuffix("…").removeprefix(before)
    assert kept == letter * (len(kept) // len(letter)), ascii(kept[-8:])


# ── Rows of earlier releases ─────────────────────────────────────────────────


@pytest.mark.parametrize("has_viewer_error", [True, False])
async def test_a_script_s_text_stays_out_of_an_older_row_s_subject(
    db: AsyncSession, has_viewer_error: bool
) -> None:
    """2026.12.3 and before queued no `viewer_error`."""
    async with inbox(
        db, "status_change", STATUS, check_type="synthetic", target="https://a.test"
    ) as box:
        await box.store(0, False, error="Script execution failed: order 4471 of Ann")
        await decide_in(db)
        (row,) = (await db.execute(select(NotificationLog))).scalars().all()
        gone = {"news"} if has_viewer_error else {"news", "viewer_error"}
        # `later` stands for a field a later release adds: it is passed over.
        row.payload = {
            **{k: v for k, v in (row.payload or {}).items() if k not in gone},
            "later": 1,
        }
        await db.flush()
        await deliver_in(db)

    (subject,) = box.subjects
    assert subject.startswith(f"🔴 DOWN: {NAME}")
    assert "Ann" not in subject


# ── Who it is from ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stored", "envelope"),
    [
        ('"a b"@example.test', '"a b"@example.test'),
        ('"a@b"@example.test', '"a@b"@example.test'),
        ("me@[192.0.2.1]", "me@[192.0.2.1]"),
        ("me@example.test,", "me@example.test"),
        ('"" <me@example.test>', "me@example.test"),
        ('" " <me@example.test>', "me@example.test"),
    ],
)
async def test_an_unnamed_sender_is_luxswirl_and_the_envelope_the_same(
    db: AsyncSession, stored: str, envelope: str
) -> None:
    async with inbox(
        db, "status_change", STATUS, provider={"from_email": stored}
    ) as box:
        await box.report(0, False, error="boom")

    message = read(box.server.messages[0])
    assert box.server.senders == [f"MAIL FROM:<{envelope}>"]
    (sender,) = message["From"].addresses
    assert (sender.display_name, sender.addr_spec) == ("LuxSwirl", envelope)
    assert header(message)[1] == f"🔴 DOWN {NAME}"
