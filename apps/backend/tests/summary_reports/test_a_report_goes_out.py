"""A report goes out once for each time it is due, however late, by the notifications' own
delivery; one that does not is on the Alerting page and holds no alive call."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.crud.summary_report_crud import SummaryReportCRUD
from app.models.enum_model import NotificationStatus, UserRole
from app.models.notification_log_model import NotificationLog
from app.models.summary_report_model import SummaryReport
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.notification_delivery_core_service import MAX_ATTEMPTS
from app.services.core.platform_health_core_service import PlatformHealthCoreService
from app.services.core.summary_report_content_core_service import (
    SummaryReportContentCoreService,
)
from app.services.core.summary_report_core_service import SummaryReportCoreService
from app.services.core.summary_report_send_core_service import (
    KEPT_SENDS,
    SummaryReportSendCoreService,
    send_summary_reports,
)
from fixtures.mail import MailServer, listening
from fixtures.summary_reports import (
    DAY,
    HOUR,
    make_fleet,
    make_mail_provider,
    make_report,
    read_mail,
    sends_of,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _again_now(db: AsyncSession, report: SummaryReport) -> None:
    """The next attempt is due."""
    for send in await sends_of(db, report):
        if send.next_attempt_at is not None:
            send.next_attempt_at = utc_now()
    await db.flush()


async def _needs(db: AsyncSession) -> list[str]:
    # As a request reads it: the pass wrote through sessions of its own.
    await db.flush()
    db.expire_all()
    health = await AlertingHealthCoreService.read(db, UserRole.ADMIN)
    return [need for need in health.needs_a_look if need.startswith("The report ")]


async def test_a_report_that_is_due_is_sent_once(db: AsyncSession) -> None:
    await make_fleet(db)
    mail = MailServer()
    async with listening(mail) as port:
        report = await make_report(db, await make_mail_provider(db, port))
        assert await send_summary_reports() == {
            "made": 1,
            "sent": 1,
            "not_sent": 0,
            "errors": 0,
        }
        again = await send_summary_reports()
    assert again == {"made": 0, "sent": 0, "not_sent": 0, "errors": 0}
    (raw,) = mail.messages
    message = read_mail(raw)
    (send,) = await sends_of(db, report)
    assert message["Message-ID"] == f"<{send.id}@example.test>"
    assert message["Subject"].startswith("Weekly report: All of it - 1 down")
    assert [part.get_content_type() for part in message.iter_parts()] == [
        "text/plain",
        "text/html",
    ]
    assert send.status == NotificationStatus.SENT
    await db.refresh(report)
    assert report.next_due_at is not None
    assert utc_now() < report.next_due_at <= utc_now() + 7 * DAY


async def test_a_server_that_was_down_for_weeks_sends_one(db: AsyncSession) -> None:
    mail = MailServer()
    async with listening(mail) as port:
        await make_report(
            db, await make_mail_provider(db, port), next_due_at=utc_now() - 20 * DAY
        )
        await send_summary_reports()
        await send_summary_reports()
    assert len(mail.messages) == 1
    assert "no check" in read_mail(mail.messages[0])["Subject"]


async def test_one_that_is_off_sends_nothing(db: AsyncSession) -> None:
    report = await make_report(db, is_enabled=False)
    assert (await send_summary_reports())["made"] == 0
    assert await sends_of(db, report) == []


async def test_a_refused_one_is_tried_again_as_the_same_mail_then_given_up(
    db: AsyncSession,
) -> None:
    mail = MailServer(answer=b"451 try later\r\n")
    async with listening(mail) as port:
        report = await make_report(db, await make_mail_provider(db, port))
        for attempt in range(1, MAX_ATTEMPTS + 1):
            assert (await send_summary_reports())["errors"] == 0
            (send,) = await sends_of(db, report)
            assert send.attempts == attempt
            # Not before its wait is over.
            await send_summary_reports()
            if attempt < MAX_ATTEMPTS:
                assert send.status == NotificationStatus.RETRYING
                (need,) = await _needs(db)
                assert "is not sent yet, and is tried again" in need
                await _again_now(db, report)
    assert send.status == NotificationStatus.FAILED
    assert len(mail.messages) == MAX_ATTEMPTS
    assert len({read_mail(raw)["Message-ID"] for raw in mail.messages}) == 1
    (need,) = await _needs(db)
    assert need.startswith("The report All of it: the last one was not sent: ")
    assert "SMTP 451" in need


async def test_a_report_that_failed_says_nothing_of_the_alerts(
    db: AsyncSession,
) -> None:
    """No notification is recorded, so whether the provider works, which the alive call
    goes by, is as it was."""
    provider = await make_mail_provider(db, 1)
    await make_report(db, provider)
    await send_summary_reports()
    assert len(await _needs(db)) == 1
    assert await db.scalar(select(func.count()).select_from(NotificationLog)) == 0
    assert not (await PlatformHealthCoreService.sends_of(db, provider)).failing


async def test_a_later_one_that_arrives_ends_the_trouble(db: AsyncSession) -> None:
    provider = await make_mail_provider(db, 1)
    report = await make_report(db, provider)
    await send_summary_reports()
    assert len(await _needs(db)) == 1
    for send in await sends_of(db, report):
        send.status, send.next_attempt_at = NotificationStatus.FAILED, None
    async with listening(MailServer()) as port:
        provider.config = {**provider.config, "port": port}
        await db.flush()
        await SummaryReportSendCoreService.send_now(db, report.id, "ann")
        await send_summary_reports()
    assert await _needs(db) == []


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"is_enabled": False}, "Its email provider is switched off"),
        ({"deleted_at": utc_now()}, "Its email provider was deleted: choose another"),
    ],
)
async def test_a_provider_that_cannot_send_is_said_before_and_after(
    db: AsyncSession, change: dict[str, Any], said: str
) -> None:
    provider = await make_mail_provider(db)
    report = await make_report(db, provider)
    for name, value in change.items():
        setattr(provider, name, value)
    await db.flush()
    db.expire_all()
    (need,) = await _needs(db)
    assert said.lower() in need.lower()
    await send_summary_reports()
    (send,) = await sends_of(db, report)
    assert (send.status, send.error_message) == (NotificationStatus.FAILED, said)


async def test_one_switched_off_while_it_waits_is_not_sent(db: AsyncSession) -> None:
    report = await make_report(db, await make_mail_provider(db, 1))
    await send_summary_reports()
    report.is_enabled, report.next_due_at = False, None
    await _again_now(db, report)
    await send_summary_reports()
    (send,) = await sends_of(db, report)
    assert send.status == NotificationStatus.SUPPRESSED


async def test_an_attempt_lost_with_its_server_is_made_again(db: AsyncSession) -> None:
    mail = MailServer()
    async with listening(mail) as port:
        report = await make_report(db, await make_mail_provider(db, port))
        assert await SummaryReportSendCoreService.make_due(db, report.id, utc_now())
        claimed, _, _ = await SummaryReportSendCoreService.claim(db, utc_now())
        assert len(claimed) == 1
        await send_summary_reports()
        assert mail.messages == []
        (send,) = await sends_of(db, report)
        send.lease_expires_at = utc_now() - timedelta(seconds=1)
        await db.flush()
        await send_summary_reports()
    assert len(mail.messages) == 1


async def test_one_that_cannot_be_made_stays_due_and_stops_no_other(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = await make_mail_provider(db, 1)
    bad = await make_report(db, provider, name="bad", next_due_at=utc_now() - DAY)
    good = await make_report(db, provider, name="good")
    make = SummaryReportContentCoreService.make

    async def breaks(db: AsyncSession, report: SummaryReport, *rest: Any) -> Any:
        if report.name == "bad":
            raise RuntimeError("no")
        return await make(db, report, *rest)

    monkeypatch.setattr(SummaryReportContentCoreService, "make", breaks)
    counts = await send_summary_reports()
    assert (counts["made"], counts["errors"]) == (1, 1)
    assert len(await sends_of(db, good)) == 1
    await db.refresh(bad)
    assert bad.next_due_at is not None
    assert any("bad: it was due" in need for need in await _needs(db))


async def test_one_changed_while_it_was_made_is_made_again(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await make_report(db)
    make = SummaryReportContentCoreService.make

    async def changed_meanwhile(db: AsyncSession, *rest: Any) -> Any:
        content = await make(db, *rest)
        report.updated_at = utc_now() + HOUR
        await db.flush()
        return content

    monkeypatch.setattr(SummaryReportContentCoreService, "make", changed_meanwhile)
    assert not await SummaryReportSendCoreService.make_due(db, report.id, utc_now())
    assert await sends_of(db, report) == []


async def test_only_the_newest_are_kept(db: AsyncSession) -> None:
    report = await make_report(db)
    content = await SummaryReportContentCoreService.make(db, report, utc_now(), 1)
    for ago in range(KEPT_SENDS + 3, 0, -1):
        send = await SummaryReportSendCoreService._store(
            db, report.id, content, utc_now() - ago * HOUR, asked_by="ann"
        )
        send.status = NotificationStatus.SENT
        await db.flush()
    await SummaryReportCRUD.keep_newest(db, report.id, KEPT_SENDS)
    assert len(await sends_of(db, report)) == KEPT_SENDS


async def test_a_page_deleted_since_is_said(db: AsyncSession) -> None:
    await make_report(db, scope="status_page", status_page_id=None)
    (need,) = await _needs(db)
    assert "its status page was deleted" in need
    assert (await SummaryReportCoreService.list_reports(db)).items[0].trouble
