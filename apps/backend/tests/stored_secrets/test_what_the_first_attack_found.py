"""What stored secrets got wrong for the people who use them, each beside what was right:
a rename refused, an agent dropped by a form, an audit line that named no secret."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import AgentApprovalStatus
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.shared.log_redaction import scrub
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.envelope import api_body
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    DATABASE,
    LOGIN,
    SECRETS,
    VALUE,
    caller,
    given,
    holder,
    make_login,
    make_secret,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


def _as_a_browser(fields: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """A browser posts each line break of a textarea as CR LF."""
    return [(n, v.replace("\r\n", "\n").replace("\n", "\r\n")) for n, v in fields]


@pytest.mark.parametrize(
    "query", ["SELECT 1", "SELECT count(*)\nFROM orders"], ids=["control", "two-lines"]
)
async def test_editor_renames_a_closed_secrets_check_on_the_web(
    db: AsyncSession, query: str
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent, query=query))
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        assert page.status_code == 200
        fields = _as_a_browser(_posted(page.text, None, display_name="renamed"))
        assert await _save(web, check, "update", fields) == 200


async def _two_agents(db: AsyncSession) -> tuple[Any, Agent, Agent, dict[str, Any]]:
    admin = await caller(db)
    a, b = await holder(db, "a"), await holder(db, "b")
    secret = api_body(await make_secret(admin, a, b))
    return admin, a, b, secret


async def _edit_form(web: Any, secret_id: str, **typed: str) -> Any:
    page = await web.get(f"/settings/secrets/{secret_id}/edit")
    data: dict[str, list[str]] = {}
    for name, value in _posted(page.text, None, **typed):
        data.setdefault(name, []).append(value)
    return await web.post(f"/settings/secrets/{secret_id}", data=data)


@pytest.mark.parametrize("status", ["paused", "disabled", "archived"])
async def test_web_save_keeps_the_agents_a_secret_names(
    db: AsyncSession, status: str
) -> None:
    admin, a, b, secret = await _two_agents(db)
    b.approval_status = AgentApprovalStatus(status)
    await db.flush()
    async with await _signed_in(db, "admin") as web:
        saved = await _edit_form(web, secret["id"], description="only a note")
        assert saved.status_code == 200, saved.text
    after = api_body(await admin.get(f"{SECRETS}/{secret['id']}"))
    assert set(after["agent_ids"]) == {str(a.id), str(b.id)}


@pytest.mark.parametrize("status", ["active", "archived"])
async def test_web_rotates_a_value_whose_only_agent_is_archived(
    db: AsyncSession, status: str
) -> None:
    admin, a = await caller(db), await holder(db, "a")
    secret = api_body(await make_secret(admin, a))
    a.approval_status = AgentApprovalStatus(status)
    await db.flush()
    async with await _signed_in(db, "admin") as web:
        saved = await _edit_form(web, secret["id"], secret_value="a-new-value-1")
        assert saved.status_code == 200, saved.text


async def test_the_audit_line_says_which_secret(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    admin, agent = await caller(db), await holder(db)
    with caplog.at_level(logging.INFO):
        await make_secret(admin, agent, name="orders-db")
    (record,) = [
        r for r in caplog.records if getattr(r, "event", "") == "stored_secret_created"
    ]
    line = scrub(dict(record.__dict__))
    assert line["origins"] == [DATABASE]  # control: the rest is kept
    assert "orders-db" in str(line)


async def test_a_viewer_reads_no_name_of_a_secret(db: AsyncSession) -> None:
    admin, viewer, agent = (
        await caller(db),
        await caller(db, "viewer"),
        await holder(db),
    )
    await make_secret(admin, agent, name="orders-db")
    made = api_body(
        await make_login(
            admin,
            agent,
            connection_string=LOGIN.replace("secret:db", "secret:orders-db"),
        )
    )
    shown = await admin.get(f"{CHECKS}/{made['id']}")
    assert "orders-db" in shown.text  # control
    for path in (CHECKS, f"{CHECKS}/{made['id']}"):
        answer = await viewer.get(path)
        assert answer.status_code == 200
        assert "orders-db" not in answer.text
        assert VALUE not in answer.text
    async with await _signed_in(db, "viewer") as web:
        for path in (f"/checks/{made['id']}/details", "/status"):
            assert "orders-db" not in (await web.get(path)).text


async def test_a_token_without_the_scope_learns_no_address_of_a_secret(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    narrow = await caller(db, "editor", ("checks:read", "checks:write"))
    await make_secret(admin, agent, editors_may_use=True)
    assert (await narrow.get(SECRETS)).status_code == 403  # control
    refused = await make_login(
        narrow,
        agent,
        connection_string="postgresql://m:{{secret:db}}@elsewhere.example.test/app",
    )
    assert refused.status_code == 422
    assert DATABASE not in refused.text


async def test_an_editor_with_a_regenerated_key_is_given_no_value(
    db: AsyncSession,
) -> None:
    admin, editor, agent = (
        await caller(db),
        await caller(db, "editor"),
        await holder(db),
    )
    await make_secret(admin, agent)
    await make_login(admin, agent)
    assert (await given(db, agent))["value"] == VALUE  # control
    answer = await editor.post(f"/api/v1/admin/agents/{agent.id}/key/regenerate")
    assert answer.is_success, answer.text
    await db.refresh(agent)
    assert (await given(db, agent))["value"] is None


@pytest.mark.parametrize(
    ("typed", "status"),
    [("plain", 201), ("{{secret:db}}", 422)],
    ids=["control", "ref"],
)
async def test_a_script_with_a_reference_is_refused(
    db: AsyncSession, typed: str, status: int
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    answer = await make_login(
        admin,
        agent,
        check_type="synthetic",
        target="https://127.0.0.1/",
        connection_string=None,
        script_code=(
            "async def run_check(page):\n"
            f"    await page.fill('#password', '{typed}')\n"
            "    return {'status': 'success'}\n"
        ),
    )
    assert answer.status_code == status, answer.text


async def test_an_editors_bulk_edit_of_a_closed_check_changes_nothing(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent, query="SELECT 1"))
    check_id = UUID(made["id"])
    ok = await CheckCoreService.bulk_modify(
        db, [check_id], CheckUpdate(interval_seconds=90), actor_is_admin=False
    )
    assert ok["success_count"] == 1, ok  # control
    for bad in (
        CheckUpdate(query="SELECT 2"),
        CheckUpdate(target="postgresql://x.example.test"),
        CheckUpdate(check_type="http", target="https://127.0.0.1/"),
    ):
        done = await CheckCoreService.bulk_modify(
            db, [check_id], bad, actor_is_admin=False
        )
        assert done["success_count"] == 0, done
    await db.flush()
    db.expire_all()
    check = await db.get(Check, check_id)
    assert check is not None
    assert (check.check_type, check.query) == ("postgres", "SELECT 1")
    assert (await given(db, agent))["value"] == VALUE
