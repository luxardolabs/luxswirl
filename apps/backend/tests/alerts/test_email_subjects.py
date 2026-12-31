"""An alert's email says its own news at a glance: an emoji, a word, the check, why.

Each case goes the way an alert goes: a result comes in an agent's report (or
stops coming), the decision worker decides it, the delivery worker mails it to a
real SMTP server on a local port, and the message is read back from its bytes.
A breach of a latency threshold or an expiring certificate is found by a check
that succeeded, so the check's status alone would call either UP.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.enum_model import AlertNews
from app.models.notification_log_model import NotificationLog
from app.notifications.news import PLATFORM_NEWS
from app.notifications.providers.base import NotificationContext
from app.notifications.providers.email import EmailNotificationProvider
from app.notifications.providers.homeassistant import HomeAssistantNotificationProvider
from app.notifications.providers.webhook import WebhookNotificationProvider
from fixtures.alert_inbox import (
    AMBER,
    GREEN,
    GREY,
    NAME,
    OVER,
    RED,
    STATUS,
    TARGET,
    body,
    certificate,
    header,
    inbox,
)
from fixtures.factories import make_check_result
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def test_a_check_down_and_up_again(db: AsyncSession) -> None:
    async with inbox(db, "status_change", STATUS) as box:
        await box.report(0, False, error="Connection timeout")
        await box.report(1, True, latency_ms=20)

    assert box.subjects == [
        f"🔴 DOWN: {NAME} - Connection timeout",
        f"✅ UP: {NAME}",
    ]
    assert [header(m) for m in box.messages] == [
        (RED, f"🔴 DOWN {NAME}"),
        (GREEN, f"✅ UP {NAME}"),
    ]
    assert TARGET in body(box.messages[0], "html")
    assert TARGET in body(box.messages[0], "plain")


async def test_a_slow_check_is_slow_and_not_up(db: AsyncSession) -> None:
    async with inbox(db, "threshold", OVER) as box:
        await box.report(0, True, latency_ms=2300.4)
        await box.report(1, True, latency_ms=120)

    assert box.subjects == [
        f"⚠️ SLOW: {NAME} - 2,300 ms",
        f"✅ LATENCY OK: {NAME} - 120 ms",
    ]
    assert [header(m) for m in box.messages] == [
        (AMBER, f"⚠️ SLOW {NAME}"),
        (GREEN, f"✅ LATENCY OK {NAME}"),
    ]


@pytest.mark.parametrize(
    ("operator", "value", "latency", "subject"),
    [
        (">=", 1000, 1000, f"⚠️ SLOW: {NAME} - 1,000 ms"),
        ("<", 5, 0.42, f"⚠️ LATENCY: {NAME} - 0.42 ms"),
        ("<=", 5, 5, f"⚠️ LATENCY: {NAME} - 5 ms"),
        ("==", 7, 7, f"⚠️ LATENCY: {NAME} - 7 ms"),
    ],
)
async def test_only_a_latency_over_its_limit_is_slow(
    db: AsyncSession, operator: str, value: float, latency: float, subject: str
) -> None:
    config = {"metric": "latency_ms", "operator": operator, "value": value}
    async with inbox(db, "threshold", config) as box:
        await box.report(0, True, latency_ms=latency)

    assert box.subjects == [subject]


async def test_a_breach_by_a_check_that_failed_is_down(db: AsyncSession) -> None:
    async with inbox(db, "threshold", OVER) as box:
        await box.report(0, False, latency_ms=2300, error="HTTP 503")
        # Fast, and still failing: no latency is OK while the check is down.
        await box.report(1, False, latency_ms=3, error="HTTP 500")

    assert box.subjects == [
        f"🔴 DOWN: {NAME} - HTTP 503",
        f"🔴 DOWN: {NAME} - HTTP 500",
    ]
    assert {header(m) for m in box.messages} == {(RED, f"🔴 DOWN {NAME}")}


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize(
    ("days", "why"),
    [
        (5, "expires in 5 days"),
        (1, "expires in 1 day"),
        (0, "expires today"),
        (-3, "expired 3 days ago"),
        (None, "expiry could not be read"),
    ],
)
async def test_a_certificate_is_the_news_whether_the_check_passed_or_not(
    db: AsyncSession, days: int | None, why: str, ok: bool
) -> None:
    error = None if ok else "TLS handshake failed"
    async with inbox(db, "ssl_cert_expiry", {"days_thresholds": [30]}) as box:
        await box.report(0, ok, metrics=certificate(days), error=error)
        await box.report(1, ok, metrics=certificate(90), error=error)

    assert box.subjects == [
        f"⚠️ CERTIFICATE: {NAME} - {why}",
        f"✅ CERTIFICATE OK: {NAME} - expires in 90 days",
    ]
    assert [header(m) for m in box.messages] == [
        (AMBER, f"⚠️ CERTIFICATE {NAME}"),
        (GREEN, f"✅ CERTIFICATE OK {NAME}"),
    ]
    # The check's own status stays what it is.
    status = "✅ UP" if ok else "🔴 DOWN"
    assert all(status in body(m, "html") for m in box.messages)


async def test_a_silent_check_and_its_return(db: AsyncSession) -> None:
    async with inbox(db, "no_data", {"missed_intervals": 3}) as box:
        scene = box.scene
        scene.check.created_at = utc_now() - timedelta(days=1)
        await db.flush()
        await box.silence_pass()
        await scene.age_log(5)
        # It reports again, and what it reports is a failure.
        db.add(
            make_check_result(
                check_id=scene.check.id, agent_id=scene.agents[0].id, success=False
            )
        )
        await db.flush()
        await box.silence_pass()

    assert box.subjects == [f"⚪ NO DATA: {NAME}", f"✅ REPORTING: {NAME}"]
    assert [header(m) for m in box.messages] == [
        (GREY, f"⚪ NO DATA {NAME}"),
        (GREEN, f"✅ REPORTING {NAME}"),
    ]
    # Nothing in it says that the check is up: nobody asked.
    for kind in ("plain", "html"):
        assert "UP" not in body(box.messages[1], kind)
        assert "REPORTING" in body(box.messages[1], kind)


async def test_an_agent_offline_and_back(db: AsyncSession) -> None:
    async with inbox(db, "agent_offline", {"missed_intervals": 3}) as box:
        agent: Agent = box.scene.agents[0]
        agent.agent_name = "prod-agent-01"
        agent.last_seen = utc_now() - timedelta(hours=1)
        await db.flush()
        await box.silence_pass()
        await box.scene.age_log(5)
        agent.last_seen = utc_now()
        await db.flush()
        await box.silence_pass()

    assert box.subjects == ["🔌 OFFLINE: prod-agent-01", "✅ ONLINE: prod-agent-01"]
    assert [header(m) for m in box.messages] == [
        (RED, "🔌 OFFLINE Agent prod-agent-01"),
        (GREEN, "✅ ONLINE Agent prod-agent-01"),
    ]


async def test_a_resend_says_what_is_so_now(db: AsyncSession) -> None:
    async with inbox(
        db, "threshold", OVER, alert={"resend_interval_minutes": 5}
    ) as box:
        await box.report(0, True, latency_ms=2300)
        await box.scene.age_log(10)
        await box.report(1, True, latency_ms=4100)

    assert box.subjects == [
        f"⚠️ SLOW: {NAME} - 2,300 ms",
        f"⚠️ SLOW: {NAME} - 4,100 ms",
    ]


# ── Custom subjects ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("where", ["alert", "provider"])
async def test_a_custom_subject_comes_out_as_written(
    db: AsyncSession, where: str
) -> None:
    custom = {
        "custom_subject": "{{EMOJI}} [{{STATUS}}] {{NAME}} - {{HOSTNAME_OR_URL}} é"
    }
    async with inbox(db, "threshold", OVER, **{where: custom}) as box:
        await box.report(0, True, latency_ms=2300)

    # {{STATUS}} is the check's own, as it was: it succeeded.
    assert box.subjects == [f"⚠️ [UP] {NAME} - {TARGET} é"]


async def test_a_value_that_looks_like_a_variable_is_text(db: AsyncSession) -> None:
    name = "{{ERROR_MESSAGE}} {{HOSTNAME_OR_URL}}"
    for custom in ({}, {"custom_subject": "🔴 DOWN: {{NAME}} - boom"}):
        async with inbox(
            db, "status_change", STATUS, alert=custom, display_name=name
        ) as box:
            await box.report(0, False, error="boom")
        assert box.subjects == [f"🔴 DOWN: {name} - boom"]


@pytest.mark.parametrize("ok", [True, False])
def test_a_test_send_says_it_is_one(ok: bool) -> None:
    said = NotificationContext(
        check_name="Test Check",
        check_type="test",
        target="test.example.com",
        agent_id=None,
        status="success" if ok else "error",
        success=ok,
        error_message=None if ok else "refused",
        is_test=True,
    )
    mail = EmailNotificationProvider(
        {
            "hostname": "mail.test",
            "port": 25,
            "from_email": "a@example.test",
            "to_email": "b@example.test",
        }
    )

    assert mail._build_message(said)["Subject"] == (
        "[TEST] ✅ UP: Test Check" if ok else "[TEST] 🔴 DOWN: Test Check - refused"
    )


@pytest.mark.parametrize(
    "news", [news for news in AlertNews if news not in PLATFORM_NEWS]
)
def test_the_news_changes_no_other_providers_values(news: AlertNews) -> None:
    said = NotificationContext(
        check_name="shop",
        check_type="http",
        target="https://shop.test",
        agent_id=None,
        status="success",
        success=True,
        latency_ms=2300,
    )
    told = replace(said, news=news)

    for build in (
        WebhookNotificationProvider._build_payload,
        HomeAssistantNotificationProvider._build_ha_payload,
    ):
        assert build(told) == build(said)
    assert (told.status_label, told.headline) == ("UP", "shop is UP")


def test_a_problem_of_luxswirls_own_never_says_that_something_is_down() -> None:
    """No check, target or response time is in it: every provider says what is wrong."""
    problem = NotificationContext(
        check_name="Agent nas",
        check_type="platform",
        target="",
        agent_id=None,
        status="problem",
        timestamp="2026-01-15T14:32:01+00:00",
        news=AlertNews.PROBLEM,
        detail="Holds 950 of the 1,000 processes its container may hold (95%)",
    )
    message = HomeAssistantNotificationProvider._build_ha_payload(problem)["msg"]
    assert message == f"PROBLEM: Agent nas: {problem.detail}"

    mail = EmailNotificationProvider(
        {
            "hostname": "mail.test",
            "port": 25,
            "from_email": "a@example.test",
            "to_email": "b@example.test",
        }
    )._build_message(problem)
    for kind in ("plain", "html"):
        part = mail.get_body((kind,))
        assert part is not None
        said = part.get_content()
        assert "950 of the 1,000 processes" in said
        for wrong in ("DOWN", "Unknown Agent", "Response Time", "No error", "N/A"):
            assert wrong not in said, (kind, wrong)


# ── The reason ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (
            f"Cannot reach {TARGET}: refused",
            "Cannot reach https://api.example.com/... refused",
        ),
        ("GET https://x.test/hook/s3cret failed", "GET https://x.test/... failed"),
        ("login mysql://u:hunter2@db.test/x failed", None),
        ("one\r\nBcc: evil@example.test\n\ttwo", "one Bcc: evil@example.test two"),
        ("a\x07b \u202egnp.exe", "a b gnp.exe"),
        ("", ""),
    ],
)
async def test_the_reason_is_one_line_with_nothing_secret(
    db: AsyncSession, error: str, why: str | None
) -> None:
    async with inbox(db, "status_change", STATUS) as box:
        await box.report(0, False, error=error)

    (message,) = box.messages
    subject = message["Subject"]
    if why is not None:
        assert subject == f"🔴 DOWN: {NAME}" + (f" - {why}" if why else "")
    assert not any(s in subject for s in ("tok3n", "s3cret", "hunter2"))
    assert message["Bcc"] is None
    assert [to.split("<")[1] for to in box.server.accepted] == ["team@example.test>"]


@pytest.mark.parametrize("letter", ["x", "é", "🙂", "e\u0301", "👩‍👩‍👧", "👍🏽"])
async def test_a_long_reason_is_cut_between_characters(
    db: AsyncSession, letter: str
) -> None:
    async with inbox(db, "status_change", STATUS) as box:
        await box.report(0, False, error=letter * 60 + " tail")

    (subject,) = box.subjects
    why = subject.removeprefix(f"🔴 DOWN: {NAME} - ")
    if len(letter) == 1:
        assert why == letter * 60 + " tail"
    else:
        assert why.endswith("…") and len(why) <= 80
        kept = why.removesuffix("…")
        assert kept and kept == letter * (len(kept) // len(letter))


async def test_a_synthetic_failure_is_named_by_its_type(db: AsyncSession) -> None:
    async with inbox(
        db, "status_change", STATUS, check_type="synthetic", target="https://a.test"
    ) as box:
        await box.report(
            0,
            False,
            error="Playwright error: Page.goto: waiting for text=s3cret-link",
            metrics={"synthetic": {"error_type": "TimeoutError"}},
        )

    (subject,) = box.subjects
    assert subject.startswith(f"🔴 DOWN: {NAME} - Synthetic check failed")
    assert "s3cret" not in subject


# ── The header as it is sent ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name",
    [
        "Überwachung Köln",
        "生産 API " * 12,
        "🙂" * 60,
        "x" * 200,
        "word " * 40,
        "a é b ü " * 20,
        "=?utf-8?q?spoof?= x",
        "tail é =?utf-8?b?8J+Zgg==?= x",
        "=?utf-8?q?a=0D=0ABcc:_evil@example.test?=",
        "مراقبة الخادم",
    ],
)
async def test_any_name_is_read_back_from_the_bytes(
    db: AsyncSession, name: str
) -> None:
    name = name.strip()
    async with inbox(db, "status_change", STATUS, display_name=name) as box:
        await box.report(0, False, error="Délai dépassé, 接続")

    raw = box.server.messages[0]
    assert max(len(line) for line in raw.split("\r\n")) <= 998
    assert box.messages[0]["Bcc"] is None
    assert box.subjects == [f"🔴 DOWN: {name} - Délai dépassé, 接続"]


# ── Rows of other releases ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("trigger", "config", "result", "subject"),
    [
        ("threshold", OVER, {"latency_ms": 2300}, f"⚠️ LATENCY: {NAME} - 2,300 ms"),
        (
            "ssl_cert_expiry",
            {"days_thresholds": [30]},
            {"metrics": certificate(5)},
            f"⚠️ CERTIFICATE: {NAME} - expires in 5 days",
        ),
    ],
)
@pytest.mark.parametrize("news", ["absent", "of a later release", 7, ["DOWN"]])
async def test_a_row_another_release_queued_is_mailed_truly(
    db: AsyncSession,
    trigger: str,
    config: dict[str, Any],
    result: dict[str, Any],
    subject: str,
    news: object,
) -> None:
    async with inbox(db, trigger, config) as box:
        await box.store(0, True, **result)
        await decide_in(db)
        (row,) = (await db.execute(select(NotificationLog))).scalars().all()
        payload = {k: v for k, v in (row.payload or {}).items() if k != "news"}
        row.payload = payload if news == "absent" else {**payload, "news": news}
        await db.flush()
        await deliver_in(db)

    assert box.subjects == [subject]


# ── Who it is from ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stored", "name", "address"),
    [
        ("me@example.test", "LuxSwirl", "me@example.test"),
        ("<me@example.test>", "LuxSwirl", "me@example.test"),
        ("Ops <me@example.test>", "Ops", "me@example.test"),
        # What only a stored one can hold: an address found in other text.
        ("mail me@example.test; x", "LuxSwirl", "me@example.test"),
        ("x; Night <me@example.test>;", "Night", "me@example.test"),
    ],
)
async def test_a_sender_with_no_name_is_luxswirl(
    db: AsyncSession, stored: str, name: str, address: str
) -> None:
    async with inbox(
        db, "status_change", STATUS, provider={"from_email": stored}
    ) as box:
        await box.report(0, False, error="boom")

    (message,) = box.messages
    (sender,) = message["From"].addresses
    assert (sender.display_name, sender.addr_spec) == (name, address)
    assert box.server.senders == [f"MAIL FROM:<{address}>"]
    assert message["Message-ID"].endswith("@example.test>")
    assert box.scene.provider.config["from_email"] == stored
