"""The create form of a synthetic check, and its bulk-import mode, as
a browser posts them."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import app
import pytest
from app.background.maintenance_handlers import bulk_check_create
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.check_core_service import CheckCoreService
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://example.com/?a=1&b=<2>')\n"
    "    return {'status': 'success', 'steps': ['\u2705 loaded']}\n"
)


async def _agent(db: AsyncSession) -> Any:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent


def _data(fields: list[tuple[str, str]]) -> dict[str, list[str]]:
    data: dict[str, list[str]] = {}
    for name, value in fields:
        data.setdefault(name, []).append(value)
    return data


@pytest.mark.parametrize("role", ["admin", "editor"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
async def test_a_synthetic_check_from_the_create_form(
    db: AsyncSession, role: str, newline: str
) -> None:
    """A browser posts a textarea's lines with CRLF."""
    agent = await _agent(db)
    async with await forms._signed_in(db, role) as web:
        page = await web.get("/checks/create-form")
        script = SCRIPT.replace("\n", newline)
        fields = forms._posted(
            page.text,
            "synthetic",
            agent_id=str(agent.id),
            display_name="syn",
            target="https://example.com",
            script_code=script,
            retry_attempts="0",
            timeout_seconds="45",
        )
        made = await web.post(
            "/checks/create", data=_data(fields), headers={"HX-Request": "true"}
        )
    checks = await CheckCoreService.list_checks_for_agent(db, agent.id)
    if role == "editor":
        assert (made.status_code, checks) == (403, [])
        return
    assert made.status_code == 200, made.text[:300]
    (check,) = checks
    assert (check.check_type, check.retry_attempts, check.timeout_seconds) == (
        "synthetic",
        0,
        45,
    )
    assert (check.script_code or "").replace("\r\n", "\n").strip() == SCRIPT.strip()
    assert not {k: v for k, v in (check.check_config or {}).items() if v is not None}


@pytest.mark.parametrize("ssl", [True, False], ids=["ssl on", "ssl off"])
@pytest.mark.parametrize("method", ["GET", "PATCH"])
async def test_a_bulk_import_stores_what_its_form_shows(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, method: str, ssl: bool
) -> None:
    monkeypatch.setitem(forms.SECTIONS, "http-bulk", {"bulk-fields", "http-fields"})
    agent = await _agent(db)
    urls = "https://192.0.2.1/a?x=1&y=2\r\n\r\nhttp://192.0.2.2\r\nexample.test\r\n"
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get("/checks/create-form")
        preview = await web.post(
            "/checks/bulk-preview",
            data={"bulk_urls": urls},
            headers={"HX-Request": "true"},
        )
        assert preview.status_code == 200, preview.text[:300]
        mark = "<!-- Preview will be loaded here via HTMX -->"
        assert mark in page.text
        typed: dict[str, str | None] = {
            "agent_id": str(agent.id),
            "bulk_urls": urls,
            "http_method": method,
            "expected_status": "204",
            "retry_attempts": "0",
            "timeout_seconds": "7",
            "interval": "90",
        }
        if not ssl:
            typed["verify_ssl"] = None
        fields = forms._posted(
            page.text.replace(mark, preview.text), "http-bulk", **typed
        )
        made = await web.post(
            "/checks/create", data=_data(fields), headers={"HX-Request": "true"}
        )
    assert made.status_code == 200, made.text[:300]
    job = (await db.execute(select(MaintenanceJob))).scalar_one()
    await bulk_check_create.handle(db, job)
    checks = await CheckCoreService.list_checks_for_agent(db, agent.id)
    assert len(checks) == 3
    assert "https://192.0.2.1/a?x=1&y=2" in {c.target for c in checks}
    for c in checks:
        assert (
            c.interval_seconds,
            c.timeout_seconds,
            c.retry_attempts,
            c.http_method,
            c.expected_status,
            c.verify_ssl,
        ) == (90, 7, 0, method, 204, ssl)


async def test_a_bulk_import_offers_no_setting_its_checks_would_not_take(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A description, a dependency and an assignment are one check's own:
    check-form.js disables their sections for the import, so a browser posts none."""
    own = {"description-field", "depends-on-field", "assignment-field"}
    monkeypatch.setattr(forms, "ALL_SECTIONS", forms.ALL_SECTIONS | own)
    script = Path(app.__file__).parent / "static/js/check-form.js"
    toggled = re.findall(
        r"showSection\(document\.getElementById\('([\w-]+)'\), oneCheck\)",
        script.read_text(),
    )
    assert set(toggled) == own
    async with await forms._signed_in(db, "admin") as web:
        page = (await web.get("/checks/create-form")).text
    monkeypatch.setitem(forms.SECTIONS, "http", {"http-fields", *own})
    monkeypatch.setitem(forms.SECTIONS, "http-bulk", {"bulk-fields", "http-fields"})
    names = {"description", "depends_on_check_id", "assignment_mode"}
    assert names <= {name for name, _ in forms._posted(page, "http")}
    assert names.isdisjoint(name for name, _ in forms._posted(page, "http-bulk"))
