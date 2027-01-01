"""The Reports page, its form and its panels."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.enum_model import NotificationStatus
from app.models.status_page_model import StatusPage
from app.models.summary_report_model import SummaryReport
from app.services.core import (
    summary_report_content_core_service as content_service,
)
from app.services.core.aggregate_refresh_core_service import (
    AggregateRefreshCoreService,
)
from fixtures.summary_reports import (
    make_fleet,
    make_mail_provider,
    make_report,
    sends_of,
)
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PAGE = "/summary-reports"


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
async def test_the_page_offers_what_a_role_may_do(db: AsyncSession, role: str) -> None:
    report = await make_report(db)
    one = f"{PAGE}/{report.id}"
    async with web_client_as(db, role) as client:
        page = (await client.get(PAGE)).text
        assert "All of it" in page
        assert f"{one}/preview" in page
        assert [
            part in page for part in (f"{PAGE}/new", f"{one}/send", f"{one}/edit")
        ] == [role != "viewer"] * 3
        statuses = {
            (await client.get(f"{PAGE}/new")).status_code,
            (await client.get(f"{one}/edit")).status_code,
        }
        assert statuses == ({204} if role == "viewer" else {200})


async def test_the_form_makes_one_and_changes_it(db: AsyncSession) -> None:
    await make_fleet(db)
    provider = await make_mail_provider(db)
    form: dict[str, Any] = {
        "name": "Customers",
        "frequency": "monthly",
        "month_day": "31",
        "send_time": "07:30",
        "time_zone": "Europe/London",
        "scope": "tags",
        "tags": ["customer"],
        "notification_provider_id": str(provider.id),
    }
    async with web_client_as(db, "editor") as client:
        made = await client.post(PAGE, data=form)
        assert made.status_code == 200, made.text
        assert "It is off" in made.headers["HX-Trigger"]
        report = (await db.scalars(select(SummaryReport))).one()
        assert (report.month_day, report.tags) == (31, ["customer"])
        shown = (await client.get(f"{PAGE}/{report.id}/edit")).text
        assert 'value="07:30"' in shown

        changed = await client.post(
            f"{PAGE}/{report.id}",
            data={**form, "scope": "all", "is_enabled": "true"},
        )
        assert "It goes out next on" in changed.headers["HX-Trigger"]
        await db.refresh(report)
        assert (report.scope, report.tags) == ("all", [])
        for missing, said in (
            ({"notification_provider_id": ""}, "Choose the email provider"),
            ({"tags": []}, "Tick the tags"),
            ({"scope": "status_page"}, "Choose the status page"),
            ({"time_zone": "Mars/Olympus"}, "is not a time zone"),
        ):
            refused = await client.post(PAGE, data={**form, **missing})
            assert said in refused.text + refused.headers.get("HX-Trigger", "")
        assert len(list(await db.scalars(select(SummaryReport)))) == 1


async def test_the_form_draws_what_a_report_has(db: AsyncSession) -> None:
    """Each control keeps its name, its id, its label and its limits, and each choice its
    own id: the script that shows a choice's fields finds them by name."""
    await make_fleet(db)
    report = await make_report(
        db, frequency="monthly", weekday=None, month_day=31, tags=["prod"], scope="tags"
    )
    async with web_client_as(db, "editor") as client:
        form = (await client.get(f"{PAGE}/{report.id}/edit")).text

    def tag(kind: str, **has: str) -> str:
        (found,) = (
            one
            for one in re.findall(rf"<{kind}\b[^>]*>", form)
            if all(f'{name}="{value}"' in one for name, value in has.items())
        )
        return found

    for kind, name, field_id in (
        ("input", "name", "report-name"),
        ("select", "notification_provider_id", "report-provider"),
        ("select", "weekday", "report-weekday"),
        ("input", "month_day", "report-month-day"),
        ("input", "send_time", "report-time"),
        ("input", "time_zone", "report-zone"),
        ("select", "status_page_id", "report-page"),
    ):
        tag(kind, name=name, id=field_id)
        tag("label", **{"for": field_id})
    assert 'maxlength="255"' in tag("input", id="report-name")
    # A day is a whole number, and the browser says so.
    day = tag("input", id="report-month-day")
    assert all(
        part in day for part in ('min="1"', 'max="31"', 'step="1"', 'value="31"')
    )
    assert 'list="report-zones"' in tag("input", id="report-zone")
    assert " checked" in tag("input", name="frequency", value="monthly")
    assert " checked" not in tag("input", name="frequency", value="weekly")
    assert " checked" in tag("input", name="tags", value="prod")
    assert " checked" not in tag("input", name="tags", value="customer")
    assert " checked" in tag("input", name="is_enabled", value="true")
    assert " disabled" in tag("fieldset", **{"data-shown-for": "frequency:weekly"})
    assert " disabled" not in tag("fieldset", **{"data-shown-for": "scope:tags"})
    ids = re.findall(r'\bid="([^"]+)"', form)
    assert len(ids) == len(set(ids)), ids
    assert set(re.findall(r'<label for="([^"]+)"', form)) <= set(ids)


async def test_a_report_is_previewed_sent_and_read(db: AsyncSession) -> None:
    await make_fleet(db)
    report = await make_report(db)
    one = f"{PAGE}/{report.id}"
    async with web_client_as(db, "editor") as client:
        preview = (await client.get(f"{one}/preview")).text
        for part in ("Nothing was sent", "Down now (1)", "Never reported", "gone"):
            assert part in preview
        for shape, word in (("down", "Down"), ("unknown", "Never reported")):
            assert re.search(
                rf"text-state-{shape}-text[^<]*<[^§]*?</svg></span>{word}</span>",
                preview,
            )
        assert "hunter2" not in preview
        assert (await client.post(f"{one}/send")).status_code == 200
        assert len(await sends_of(db, report)) == 1
        last = (await client.get(f"{one}/last")).text
        assert "Goes out within a minute, asked for by " in last
        assert "goes out within a minute" in (await client.get(PAGE)).text
        assert (await client.delete(one)).status_code == 200
        assert "No report yet" in (await client.get(PAGE)).text


async def test_with_no_email_provider_the_page_says_what_is_missing(
    db: AsyncSession,
) -> None:
    async with web_client_as(db, "admin") as client:
        page = (await client.get(PAGE)).text
    assert "there is none yet" in page
    assert "New Report" not in page


async def test_a_long_report_that_did_not_arrive_is_read_whole(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time before beside each check, what the lists leave out, and why it failed."""

    async def always(db: AsyncSession) -> datetime:
        return utc_now() - timedelta(days=60)

    monkeypatch.setattr(AggregateRefreshCoreService, "results_known_from", always)
    monkeypatch.setattr(content_service, "MAX_LISTED", 4)
    monkeypatch.setattr(content_service, "MAX_NAMED", 1)
    await make_fleet(db)
    report = await make_report(db, scope="tags", tags=["customer", "prod", "rack-1"])
    one = f"{PAGE}/{report.id}"
    async with web_client_as(db, "editor") as client:
        await client.post(f"{one}/send")
        (send,) = await sends_of(db, report)
        send.status, send.error_message = NotificationStatus.FAILED, "SMTPException"
        await db.flush()
        last = (await client.get(f"{one}/last")).text
        page = (await client.get(PAGE)).text

    for part in (
        "SMTPException",
        "before: ",
        "more</p>",
        "did better and are left out",
    ):
        assert part in last, part
    assert last.count("before: ") >= 2
    assert "rack-1" in page


async def test_a_report_of_nothing_says_so(db: AsyncSession) -> None:
    status_page = StatusPage(name="Empty", slug="empty", items=[])
    db.add(status_page)
    await db.flush()
    report = await make_report(db, scope="status_page", status_page_id=status_page.id)
    async with web_client_as(db, "editor") as client:
        preview = (await client.get(f"{PAGE}/{report.id}/preview")).text
        form = (await client.get(f"{PAGE}/{report.id}/edit")).text
    assert "It is about no check at all." in preview
    assert f'value="{status_page.id}" selected' in form
