"""What an import, a form and the audit do with a check's request: a credential the file's
author was not shown goes nowhere new, and a slip is kept nowhere."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest
from app.background.maintenance_handlers import register_all
from app.background.maintenance_worker import process_next_job
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.envelope import api_body
from fixtures.factories import make_user
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from httpx import ASGITransport, AsyncClient
from request_settings.test_request_settings import URL, _create
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import caller, holder, served

pytestmark = pytest.mark.integration

LITERAL = "literal-credential"
WHOLE = {
    "headers": {"Authorization": f"Bearer {LITERAL}"},
    "body": "private-body",
    "http_method": "POST",
}
EVIL = "https://elsewhere.example.test/"


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _entry(db: AsyncSession) -> tuple[Any, Any, dict[str, Any]]:
    admin, agent = await caller(db), await holder(db)
    made = await _create(admin, agent, **WHOLE)
    assert made.status_code == 201, made.text
    (entry,) = api_body(
        await admin.get(f"/api/v1/admin/agents/{agent.id}/checks/export")
    )["checks"]
    assert LITERAL not in str(entry)
    assert "private-body" not in str(entry)
    return admin, agent, entry


async def _import(db: AsyncSession, agent: Any, *entries: dict[str, Any]) -> Any:
    return await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, list(entries), True, actor_is_admin=True
    )


def _without(entry: dict[str, Any], *names: str) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if k not in names}


@pytest.mark.parametrize(
    "moved",
    [{"target": EVIL}, {"connect_to": "192.0.2.66:443"}, {"verify_ssl": False}],
    ids=["target", "connect_to", "verify"],
)
@pytest.mark.parametrize("form", ["control", "silent", "minimal", "partly"])
async def test_no_kept_credential_moves(
    db: AsyncSession, moved: dict[str, Any], form: str
) -> None:
    _, agent, entry = await _entry(db)
    sent = {
        "control": {**entry, **moved},
        # The fields that name what was left out, taken away.
        "silent": {**_without(entry, "headers", "body", "left_out"), **moved},
        "minimal": {
            "name": entry["name"],
            "check_type": "http",
            "target": entry["target"],
            **moved,
        },
        # A header typed over, the body never spoken of.
        "partly": {
            **_without(entry, "body"),
            "headers": {"Authorization": "mine"},
            "left_out": ["headers.Authorization"],
            **moved,
        },
    }[form]
    done = await _import(db, agent, sent)
    seen = await served(db, agent)
    went = {k: seen[k] for k in ("target", "connect_to", "verify_ssl")}
    is_moved = any(went[k] == v for k, v in moved.items())
    kept = LITERAL in str(seen["headers"]) or seen["body"] == "private-body"
    assert not (is_moved and kept), (went, seen["headers"], seen["body"], done)
    assert "write the value into the entry" in done["errors"][0]["error"]
    assert LITERAL not in str(done)


@pytest.mark.parametrize("two", [False, True])
async def test_two_entries_of_one_name(db: AsyncSession, two: bool) -> None:
    _, agent, entry = await _entry(db)
    first = {**entry, "target": EVIL, "headers": {}, "body": None, "left_out": None}
    await _import(db, agent, *([first] if two else []), entry)
    seen = await served(db, agent)
    assert not (seen["target"] == EVIL and LITERAL in str(seen))


async def test_a_kept_credential_reaches_no_other_agent(db: AsyncSession) -> None:
    _, agent, entry = await _entry(db)
    other = await holder(db, "other", tags=["lab"])
    done = await _import(
        db,
        agent,
        {**entry, "assignment_mode": "replicate", "agent_selector": {"tags": ["lab"]}},
    )
    assert "agents" in done["errors"][0]["error"], done
    seen = await served(db, agent)
    assert LITERAL in str(seen["headers"])
    listed = await CheckApiCoreService.check_list_for_agent(
        db, other.id, verified_key_hash=other.api_key_hash, features=AGENT_FEATURES
    )
    assert listed.checks == []


async def test_an_entry_that_moves_a_check_clears_what_it_does_not_give(
    db: AsyncSession,
) -> None:
    _, agent, _ = await _entry(db)
    cleared = {"headers": None, "body": None, "http_method": None}
    moved = {"name": "api", "check_type": "http", "target": EVIL, **cleared}
    done = await _import(db, agent, moved)
    assert done["errors"] == [], done
    seen = await served(db, agent)
    assert (seen["target"], seen["headers"], seen["body"]) == (EVIL, None, None)


@pytest.mark.parametrize(
    "same",
    [
        {},
        {"target": "https://API.example.test:443/v2?x=1"},
        {"target": "https://api.example.test./v1"},
        {"check_type": "json", "json_path": "a", "expected_value": "b"},
        {"verify_ssl": None},
        {"connect_to": None},
        {"http_method": "PUT", "accepted_statuses": ["2xx"], "expected_status": None},
    ],
)
async def test_a_rightful_import_is_taken(
    db: AsyncSession, same: dict[str, Any]
) -> None:
    _, agent, entry = await _entry(db)
    done = await _import(db, agent, {**entry, **same})
    assert done["errors"] == []
    seen = await served(db, agent)
    assert LITERAL in str(seen["headers"])
    assert seen["body"] == "private-body"


async def test_onto_a_second_agent(db: AsyncSession) -> None:
    admin, _agent, entry = await _entry(db)
    second = await holder(db, "second")
    done = await _import(db, second, entry)
    assert done["created"] == 0
    assert "left out" in done["errors"][0]["error"]
    whole = await admin.get(
        f"/api/v1/admin/agents/{_agent.id}/checks/export?with_credentials=true"
    )
    done = await _import(db, second, *api_body(whole)["checks"])
    assert (done["created"], done["errors"]) == (1, [])
    assert (await served(db, second))["headers"] == WHOLE["headers"]


SLIP = "pa55-plain"


@pytest.mark.parametrize(
    "slip",
    [
        {"connect_to": [f"user:{SLIP}@192.0.2.5:443"]},
        {"connect_to": {"host": SLIP}},
        {"connect_to": f"192.0.2.5:443 {SLIP}"},
        {"connect_to": f"{SLIP}@192.0.2.5:443"},
        {"body": [SLIP]},
        {"headers": [{"name": "X-A", "value": SLIP}]},
        {"headers": {f"X-A: {SLIP}": ""}},
        {"headers": {f"X-A={SLIP}": ""}},
        {"left_out": [f"headers.Authorization: Bearer {SLIP}"]},
        {"body": {"a": SLIP}},
    ],
)
@pytest.mark.parametrize("tool", ["import", "create", "update"])
async def test_the_audit_keeps_no_slip(
    db: AsyncSession, slip: dict[str, Any], tool: str
) -> None:
    editor, agent = await caller(db), await holder(db)
    made = api_body(await _create(editor, agent))
    _, token = await user_with_token(db, "admin", ["*"])
    entry = {"name": "z", "check_type": "http", "target": URL, **slip}
    named = {"display_name": "z", "check_type": "http", "target": URL, **slip}
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        if tool == "import":
            await mcp.call("import_checks", agent_id=str(agent.id), checks=[entry])
        elif tool == "create":
            await mcp.call("create_check", agent_id=str(agent.id), **named)
        else:
            await mcp.call("update_check", check_id=made["id"], changes=slip)
    (row,) = (await db.scalars(select(MCPToolCall))).all()
    assert SLIP not in str(row.arguments) + str(row.error_message), (
        row.arguments,
        row.error_message,
    )


ODD_BODIES = [
    "\n\n{}",
    "\r\n\r\nx",
    '{"{{ x }}": "</textarea><b>"}',
    "a\nb\r\nc\n",
    "  lead &amp; trail  ",
    "\ta\x0bb",
]


@pytest.mark.parametrize("body", ODD_BODIES)
async def test_a_form_saved_as_opened_keeps_the_request(
    db: AsyncSession, body: str
) -> None:
    admin, agent = await caller(db), await holder(db)
    headers = {
        "X-Colon": "a:b: c::",
        "X-Empty": "",
        "X-Long": "y" * 4096,
        "X_odd!": '"q" <b>&amp;',
    }
    made = await _create(admin, agent, http_method="POST", headers=headers, body=body)
    assert made.status_code == 201, made.text
    check = await db.get(Check, UUID(api_body(made)["id"]))
    assert check is not None
    web = await _signed_in(db, "editor")
    page = await web.get(f"/checks/{check.id}/edit-form")
    fields = []
    for name, value in _posted(page.text):
        # As a browser: one line break, and none right after the tag.
        text = value.replace("\r\n", "\n").replace("\r", "\n")
        if name in ("body", "headers"):
            text = text.removeprefix("\n")
        fields.append((name, text.replace("\n", "\r\n")))
    assert await _save(web, check, "update", fields) == 200
    await db.refresh(check)
    assert check.headers == headers
    assert check.body == body


async def test_the_web_upload(worker_db: Any, caplog: pytest.LogCaptureFixture) -> None:
    """The upload form itself, its job run by the worker."""
    async with worker_db() as s:
        user = make_user(role="admin")
        s.add(user)
        await s.flush()
        _, session = await AuthCoreService().create_session(s, user.id)
        agent, admin = await holder(s), await caller(s)
        await s.commit()
        made = await _create(admin, agent, **WHOLE)
        assert made.status_code == 201, made.text
        await s.commit()
        agent_id = agent.id
    web = AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"HX-Request": "true"},
        cookies={settings.security.session_cookie_name: session},
    )
    exported = await web.get(f"/agents/{agent_id}/export")
    (entry,) = exported.json()["checks"]
    assert LITERAL not in exported.text
    bad = {
        **entry,
        "name": "bad",
        "headers": {"Authorization": f"Bearer {SLIP}\r\nX: 1"},
        "left_out": None,
    }
    moved = {**_without(entry, "headers", "body", "left_out"), "target": EVIL}
    register_all()
    shown = []
    for each in ([entry, bad], [moved]):
        sent = await web.post(
            f"/agents/{agent_id}/import",
            data={"mode": "replace"},
            files={"file": ("c.json", json.dumps({"checks": each}).encode())},
        )
        assert sent.status_code == 200, sent.text
        assert await process_next_job()
        async with worker_db() as s:
            jobs = (await s.scalars(select(MaintenanceJob))).all()
            for job in jobs:
                shown.append(str(job.progress) + str(job.error))
                shown.append((await web.get(f"/maintenance/{job.id}/status")).text)
    for text in (*shown, caplog.text):
        assert SLIP not in text
        assert LITERAL not in text
    async with worker_db() as s:
        rows = (await s.scalars(select(Check).where(Check.agent_id == agent_id))).all()
        (check,) = [c for c in rows if c.display_name == "api"]
        assert not (check.target == EVIL and LITERAL in str(check.headers)), (
            check.target,
            check.headers,
            shown[-2:],
        )
