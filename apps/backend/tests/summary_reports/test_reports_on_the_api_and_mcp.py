"""Summary reports on the admin API and MCP: read by any token, changed and sent by an
editor's, previewed, sent and read back."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.models.status_page_model import StatusPage
from app.services.core import summary_report_core_service as service
from fixtures.envelope import api_body
from fixtures.factories import make_notification_provider
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outages import admin_api
from fixtures.summary_reports import make_fleet, make_mail_provider, make_report
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PATH = "summary-reports"


async def test_a_report_from_its_making_to_its_last_word(db: AsyncSession) -> None:
    await make_fleet(db)
    provider = await make_mail_provider(db)
    async with admin_api(db, "editor") as api:
        made = await api.send(
            "POST",
            PATH,
            json={
                "name": "Customers",
                "tags": ["customer"],
                "time_zone": "Europe/London",
                "notification_provider_id": str(provider.id),
            },
        )
        assert made.status_code == 201, made.text
        report = api_body(made)
        assert not report["is_enabled"]
        assert report["next_due_at"] is None
        assert (report["weekday"], report["send_time"]) == ("monday", "08:00")
        assert (report["scope"], report["trouble"]) == ("tags", None)
        one = f"{PATH}/{report['id']}"

        preview = await api.get(f"{one}/preview")
        assert "web" in preview["text"]
        assert "db" not in {each["name"] for each in preview["content"]["checks"]}
        assert (await api.send("GET", f"{one}/last")).status_code == 404

        sent = await api.send("POST", f"{one}/send")
        assert sent.status_code == 202, sent.text
        assert api_body(sent)["status"] == "pending"
        # One is on its way: a second would only be the same mail twice.
        assert (await api.send("POST", f"{one}/send")).status_code == 409
        last = await api.get(f"{one}/last")
        assert last["send"]["id"] == api_body(sent)["id"]
        assert last["report"]["subject"].startswith("Weekly report: Customers - ")

        on = await api.send("PATCH", one, json={"is_enabled": True})
        assert api_body(on)["next_due_at"] is not None
        assert [each["id"] for each in (await api.get(PATH))["items"]] == [report["id"]]
        assert (await api.send("DELETE", one)).status_code == 204
        assert (await api.send("GET", one)).status_code == 404


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ({"weekday": "friday", "frequency": "monthly"}, "takes a month_day"),
        ({"month_day": 3}, "takes a weekday"),
        ({"tags": ["a"], "status_page_id": "page"}, "not both"),
        ({"status_page_id": str(uuid4())}, "No status page has the id"),
        ({"notification_provider_id": str(uuid4())}, "No notification provider has"),
        ({"notification_provider_id": "webhook"}, "sends no email"),
        ({"time_zone": "Mars/Olympus"}, "body.time_zone"),
        ({"send_time": "25:00"}, "send_time"),
        ({"month_day": 32, "frequency": "monthly"}, "month_day"),
        ({"name": " "}, "name"),
        ({"recipients": ["a@b.test"]}, "extra_forbidden"),
    ],
)
async def test_what_makes_no_report_is_refused(
    db: AsyncSession, body: dict[str, Any], said: str
) -> None:
    mail = await make_mail_provider(db)
    webhook = make_notification_provider()
    page = StatusPage(name="Shop", slug="shop", is_public=False, items=[])
    db.add_all([webhook, page])
    await db.flush()
    named = {"webhook": str(webhook.id), "page": str(page.id)}
    sent = {"name": "x", "notification_provider_id": str(mail.id), **body}
    async with admin_api(db, "editor") as api:
        refused = await api.send(
            "POST", PATH, json={k: named.get(str(v), v) for k, v in sent.items()}
        )
        assert refused.status_code == 422, refused.text
        assert said in refused.text
        assert (await api.get(PATH))["items"] == []


async def test_a_change_leaves_the_rest_and_moves_the_next_one_only_with_its_schedule(
    db: AsyncSession,
) -> None:
    report = await make_report(db)
    overdue = report.next_due_at
    async with admin_api(db, "editor") as api:

        async def change(**fields: Any) -> dict[str, Any]:
            answer = await api.send("PATCH", f"{PATH}/{report.id}", json=fields)
            assert answer.status_code == 200, answer.text
            changed: dict[str, Any] = api_body(answer)
            return changed

        named = await change(name="Renamed")
        assert (named["name"], named["send_time"]) == ("Renamed", "08:00")
        await db.refresh(report)
        # The one that is late is still owed.
        assert report.next_due_at == overdue
        monthly = await change(frequency="monthly")
        assert (monthly["weekday"], monthly["month_day"]) == (None, 1)
        await db.refresh(report)
        assert report.next_due_at is not None
        assert report.next_due_at > utc_now()
        assert (await change(is_enabled=False))["next_due_at"] is None


async def test_one_whose_page_and_provider_are_gone_can_still_be_switched_off(
    db: AsyncSession,
) -> None:
    provider = await make_mail_provider(db)
    report = await make_report(db, provider, scope="status_page", status_page_id=None)
    provider.soft_delete()
    await db.flush()
    async with admin_api(db, "editor") as api:
        off = api_body(
            await api.send("PATCH", f"{PATH}/{report.id}", json={"is_enabled": False})
        )
        # Never about every check because something else of it was changed.
        assert (off["is_enabled"], off["scope"]) == (False, "status_page")
        refused = await api.send("POST", f"{PATH}/{report.id}/send")
        assert refused.status_code == 422
        assert "was deleted" in refused.text


async def test_a_viewer_reads_and_changes_nothing(db: AsyncSession) -> None:
    await make_fleet(db)
    report = await make_report(db)
    one = f"{PATH}/{report.id}"
    async with admin_api(db, "viewer") as api:
        assert (await api.get(one))["name"] == "All of it"
        assert "hunter2" not in str(await api.get(f"{one}/preview"))
        body = {"name": "x", "notification_provider_id": str(uuid4())}
        for method, path, sent in (
            ("POST", PATH, body),
            ("PATCH", one, {"name": "x"}),
            ("POST", f"{one}/send", None),
            ("DELETE", one, None),
        ):
            assert (await api.send(method, path, json=sent)).status_code == 403
    async with admin_api(db, "admin", ["alerts:read"]) as api:
        assert (await api.send("GET", one)).status_code == 200
        # What it says names every check.
        assert (await api.send("GET", f"{one}/preview")).status_code == 403
        assert (await api.send("GET", f"{one}/last")).status_code == 403


async def test_there_can_be_only_so_many(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_REPORTS", 1)
    provider = await make_mail_provider(db)
    await make_report(db, provider)
    async with admin_api(db, "editor") as api:
        refused = await api.send(
            "POST",
            PATH,
            json={"name": "x", "notification_provider_id": str(provider.id)},
        )
    assert refused.status_code == 422
    assert "at most 1 reports" in refused.text


async def test_the_tools_do_all_of_it(db: AsyncSession) -> None:
    await make_fleet(db)
    provider = await make_mail_provider(db)
    _, editor = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(editor) as mcp:
        made = await mcp.call(
            "create_summary_report",
            {
                "name": "Monthly",
                "frequency": "monthly",
                "notification_provider_id": str(provider.id),
            },
        )
        by_id = {"report_id": made["id"]}
        preview = await mcp.call("preview_summary_report", by_id)
        assert set(preview) == {"subject", "text"}
        assert preview["subject"].startswith("Monthly report: Monthly - 1 down")
        await mcp.call("send_summary_report", by_id)
        last = await mcp.call("get_last_summary_report", by_id)
        assert last["send"]["status"] == "pending"
        assert set(last["report"]) == {"subject", "text"}
        on = await mcp.call(
            "update_summary_report", {**by_id, "changes": {"is_enabled": True}}
        )
        assert on["next_due_at"] is not None
        assert (await mcp.call("get_summary_report", by_id))["is_enabled"]
        assert len((await mcp.call("list_summary_reports"))["items"]) == 1
        assert "month_day" in await mcp.refused(
            "update_summary_report", {**by_id, "changes": {"weekday": "monday"}}
        )
    _, viewer = await make_mcp_token(db, "viewer", ["*"])
    async with mcp_client(viewer) as mcp:
        assert "send_summary_report" not in await mcp.tools()
        assert (await mcp.call("preview_summary_report", by_id))["text"]
