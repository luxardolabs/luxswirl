"""What a summary report says: the figures of the pages, as a viewer reads them, what
needs a person on top and the worst first."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.enum_model import UptimeGroupBy
from app.models.status_page_model import StatusPage
from app.models.summary_report_model import SummaryReport
from app.schemas.summary_report_schema import ReportContent
from app.schemas.uptime_report_schema import UptimeReportQuery
from app.services.core import summary_report_content_core_service as content_service
from app.services.core.aggregate_refresh_core_service import (
    AggregateRefreshCoreService,
)
from app.services.core.summary_report_content_core_service import (
    SummaryReportContentCoreService,
)
from app.services.core.uptime_report_core_service import UptimeReportCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
)
from fixtures.heartbeats import make_heartbeat, set_calls, stored_result
from fixtures.summary_reports import (
    DAY,
    HOUR,
    make_fleet,
    make_mail_provider,
    make_report,
)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _all_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Results are kept for as long as is asked: a test's database is new each day."""

    async def known_from(db: AsyncSession) -> datetime:
        return utc_now() - 365 * DAY

    monkeypatch.setattr(AggregateRefreshCoreService, "results_known_from", known_from)


async def _made(
    db: AsyncSession, report: SummaryReport | None = None, hours: int = 168
) -> ReportContent:
    return await SummaryReportContentCoreService.make(
        db, report or await make_report(db), utc_now(), hours
    )


def _needs(content: ReportContent) -> dict[str, dict[str, str]]:
    return {
        need.title.split(":")[0]: {check.name: check.says for check in need.checks}
        for need in content.needs_a_look
    }


async def test_what_needs_a_person_is_on_top_and_the_worst_first(
    db: AsyncSession,
) -> None:
    await make_fleet(db)
    said = await _made(db)

    needs = _needs(said)
    assert list(needs) == [
        "Down now",
        "Never reported",
        "Silent",
        "Left out of alerting",
    ]
    assert list(needs["Down now"]) == ["db"]
    assert needs["Down now"]["db"].startswith("Since ")
    assert needs["Never reported"]["idle"].startswith("No result since it was made")
    assert needs["Silent"]["gone"].startswith("Its last result was ")
    # One switched off is no gap in alerting.
    assert set(needs["Left out of alerting"]) == {"web", "db", "mail", "idle", "gone"}
    assert [(check.name, check.state) for check in said.checks] == [
        ("db", "down"),
        ("idle", "never_reported"),
        ("gone", "silent"),
        ("web", "up"),
        ("mail", "up"),
        ("off", "disabled"),
    ]
    assert said.headline == ("1 down, 1 never reported, 1 silent, 5 without an alert")


async def test_every_figure_is_the_uptime_reports(db: AsyncSession) -> None:
    await make_fleet(db)
    said = await _made(db)
    page = await UptimeReportCoreService.report(
        db, UptimeReportQuery(group_by=UptimeGroupBy.CHECK, days=7)
    )

    def figures(name: str, uptime: Any, outages: int, seconds: int) -> tuple[Any, ...]:
        return name, uptime, outages, round(seconds / 30)

    assert {
        figures(
            each.name,
            each.period.uptime_percent,
            each.period.outages,
            each.period.downtime_seconds,
        )
        for each in said.checks
    } == {
        figures(each.name, each.uptime_percent, each.outages, each.downtime_seconds)
        for each in page.groups.items
    }
    web = next(each for each in said.checks if each.name == "web")
    assert (web.period.outages, web.period.downtime_seconds) == (1, 180)


async def test_the_week_before_has_its_own_outages_alone(db: AsyncSession) -> None:
    await make_fleet(db)
    before = {each.name: each.before for each in (await _made(db)).checks}
    assert before["web"] is not None
    assert (before["web"].outages, before["web"].downtime_seconds) == (1, 120)
    # Two of its four results of then failed.
    assert before["web"].uptime_percent == 50
    assert before["db"] is not None
    assert (before["db"].outages, before["db"].uptime_percent) == (0, None)


async def test_an_outage_over_both_weeks_is_split_where_they_meet(
    db: AsyncSession,
) -> None:
    now = utc_now()
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="long", interval_seconds=3600)
    db.add(check)
    await db.flush()
    # Down from 7 days and 10 hours ago to 6 days and 10 hours ago.
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=now - 7 * DAY - 11 * HOUR + hour * HOUR,
            success=not 1 <= hour <= 24,
        )
        for hour in range(26)
    )
    await db.flush()
    (long,) = (await _made(db)).checks
    assert long.before is not None
    assert (long.period.outages, long.before.outages) == (1, 1)
    assert long.period.downtime_seconds == pytest.approx(14 * 3600, abs=60)
    assert long.before.downtime_seconds == pytest.approx(10 * 3600, abs=60)


async def test_it_is_written_as_a_viewer_reads(db: AsyncSession) -> None:
    await make_fleet(db)
    mail = SummaryReportContentCoreService.written(await _made(db))
    for part in (mail.subject, mail.text, mail.html):
        assert "hunter2" not in part
        assert "root" not in part
    assert "refused postgresql://db.lan" in mail.text


async def test_a_job_that_never_called_and_one_waited_for(db: AsyncSession) -> None:
    await make_heartbeat(db, display_name="backup")
    again, _ = await make_heartbeat(db, display_name="sync")
    await set_calls(db, again, due=DAY, called=-DAY)
    late, _ = await make_heartbeat(db, display_name="nightly")
    await stored_result(db, late, DAY)
    await set_calls(db, late, due=timedelta(minutes=5), called=-DAY)
    said = await _made(db)
    assert _needs(said)["Never reported"]["backup"].startswith("No call since")
    assert "sync" not in _needs(said)["Never reported"]
    assert {each.name: each.state for each in said.checks}["sync"] == "waiting"
    # As the dashboard has it: due, and still within its grace.
    assert {each.name: each.state for each in said.checks}["nightly"] == "late"


async def test_a_quiet_week_says_so(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="web")
    alert = make_alert(is_global=True)
    db.add_all([check, alert])
    await db.flush()
    provider = await make_mail_provider(db)
    db.add_all(
        [
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
            make_check_result(check_id=check.id, agent_id=agent.id),
        ]
    )
    await db.flush()
    said = await _made(db, await make_report(db, provider))
    mail = SummaryReportContentCoreService.written(said)
    assert mail.subject == "Weekly report: All of it - it is up"
    assert "NEEDS A LOOK\nNothing.\n" in mail.text
    assert "100% up, no outage" in mail.text


async def test_which_checks_it_is_about(db: AsyncSession) -> None:
    fleet = await make_fleet(db)
    page = StatusPage(
        name="Shop",
        slug="shop",
        is_public=False,
        items=[{"type": "check", "order": 0, "check_id": str(fleet["mail"].id)}],
    )
    db.add(page)
    await db.flush()

    async def names(**over: Any) -> tuple[set[str], str]:
        said = await _made(db, await make_report(db, **over))
        return {each.name for each in said.checks}, said.about

    assert await names(scope="tags", tags=["customer"]) == (
        {"web", "mail"},
        "the checks tagged customer",
    )
    # An agent's tag brings what it runs, as on a status page.
    assert len((await names(scope="tags", tags=["rack-1"]))[0]) == 6
    assert await names(scope="status_page", status_page_id=page.id) == (
        {"mail"},
        "the status page Shop",
    )
    # Never every check instead.
    assert await names(scope="status_page", status_page_id=None) == (
        set(),
        "a status page that was deleted",
    )


async def test_a_long_list_is_cut_and_says_how_much_it_leaves_out(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content_service, "MAX_LISTED", 2)
    monkeypatch.setattr(content_service, "MAX_NAMED", 1)
    monkeypatch.setattr(content_service, "READ_AT_ONCE", 4)
    await make_fleet(db)
    said = await _made(db)
    assert [each.name for each in said.checks] == ["db", "idle"]
    mail = SummaryReportContentCoreService.written(said)
    for part in (mail.text, mail.html):
        assert "4 more checks did better and are left out" in part
        assert "and 4 more" in part


async def test_the_time_before_is_left_out_where_it_is_not_known(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def known_from(db: AsyncSession) -> datetime:
        return utc_now() - 3 * DAY

    monkeypatch.setattr(AggregateRefreshCoreService, "results_known_from", known_from)
    await make_fleet(db)
    said = await _made(db)
    assert said.overall_before is None
    assert all(each.before is None for each in said.checks)
    text = SummaryReportContentCoreService.written(said).text
    assert "Outages and time down are counted since" in text
    assert "The time before is not compared" in text


async def test_the_mail_loads_nothing_and_escapes_what_it_quotes(
    db: AsyncSession,
) -> None:
    fleet = await make_fleet(db)
    fleet["db"].display_name = '<img src="https://evil.test/x.png">'
    await db.flush()
    html = SummaryReportContentCoreService.written(await _made(db)).html
    assert "&lt;img" in html
    assert re.findall(r"<(?:img|link|script|a|iframe)\b", html) == []
    assert re.findall(r"url\(|@import|src=\"", html) == []
    assert "width=device-width" in html


async def test_times_are_in_the_reports_own_zone(db: AsyncSession) -> None:
    report = await make_report(db, time_zone="Asia/Tokyo")
    now = datetime.fromisoformat("2026-12-28T20:00:00+00:00")
    said = await SummaryReportContentCoreService.make(db, report, now, 168)
    text = SummaryReportContentCoreService.written(said).text
    assert "to Tue 29 Dec 2026 05:00 (Asia/Tokyo)" in text
    assert "It is about no check at all." in text
