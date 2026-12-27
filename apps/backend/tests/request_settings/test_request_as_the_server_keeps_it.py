"""An http check's headers and body as the server keeps them."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.check_model import Check
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.envelope import api_body
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from request_settings.test_request_settings import _create
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import CHECKS, caller, holder, make_secret, served

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


@pytest.mark.parametrize(
    "host", ["evil.example", "stra\u00dfe.example", "xn--strae-oqa.example"]
)
async def test_an_editor_points_a_secret_at_no_other_name(
    db: AsyncSession, host: str
) -> None:
    admin, editor, agent = (
        await caller(db),
        await caller(db, "editor"),
        await holder(db),
    )
    made = await make_secret(
        admin, agent, origins=["https://strasse.example"], editors_may_use=True
    )
    assert made.status_code == 201, made.text
    bearer = {"headers": {"Authorization": "Bearer {{secret:db}}"}}
    fine = await _create(editor, agent, target="https://strasse.example/", **bearer)
    assert fine.status_code == 201, fine.text
    await editor.delete(f"{CHECKS}/{api_body(fine)['id']}")

    away = await _create(editor, agent, target=f"https://{host}/", **bearer)
    if away.status_code == 201:
        check = await served(db, agent)
        raise AssertionError((check["target"], check["secrets"]))
    assert away.status_code == 422, away.text


@pytest.mark.parametrize(
    "body", ['{"note": "hunter2-in-body"}', {"note": "hunter2-in-body"}]
)
@pytest.mark.parametrize("tool", ["create_check", "update_check"])
async def test_the_audit_hides_a_body_however_it_is_sent(
    db: AsyncSession, body: Any, tool: str
) -> None:
    agent = await holder(db)
    made = api_body(await _create(await caller(db, "editor"), agent))
    _, token = await user_with_token(db, "editor", ["*"])
    fields = {"http_method": "POST", "body": body}
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        if tool == "create_check":
            await mcp.call(
                tool,
                agent_id=str(agent.id),
                display_name="other",
                check_type="http",
                target="https://api.example.test/",
                **fields,
            )
        else:
            await mcp.call(tool, check_id=made["id"], changes=fields)
    kept = str([call.arguments for call in await db.scalars(select(MCPToolCall))])
    assert "http_method" in kept
    assert "hunter2-in-body" not in kept


@pytest.mark.parametrize(
    "typed",
    [
        "Authorization: Bearer ghp_wrappedCredential0123456789",
        "Authorization: Bearer\r\nghp_wrappedCredential0123456789",
    ],
)
async def test_a_wrapped_header_line_shows_a_viewer_no_credential(
    db: AsyncSession, typed: str
) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    made = api_body(await _create(editor, agent))
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        fields = [(n, typed if n == "headers" else v) for n, v in _posted(page.text)]
        status = await _save(web, check, "update", fields)
    viewer = await caller(db, "viewer")
    seen = (await viewer.get(f"{CHECKS}/{check.id}")).text
    assert "ghp_wrapped" not in seen, (status, seen)


@pytest.mark.parametrize("left_out", [None, ["headers.X-Key"]])
async def test_a_value_written_into_an_entry_is_what_is_stored(
    db: AsyncSession, left_out: list[str] | None
) -> None:
    admin, agent = await caller(db), await holder(db)
    made = api_body(await _create(admin, agent, headers={"X-Key": "old-one"}))
    path = f"/api/v1/admin/agents/{agent.id}/checks/export"
    (entry,) = api_body(await admin.get(path))["checks"]
    assert entry["left_out"] == ["headers.X-Key"]
    entry = {**entry, "headers": {"X-Key": "rotated"}, "left_out": left_out}
    done = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [entry], True, actor_is_admin=True
    )
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    await db.refresh(check)
    assert check.headers == {"X-Key": "rotated"} or done["errors"], done


def _as_a_browser_reads(page: str) -> str:
    """HTML: a line break right after `<textarea ...>` is dropped."""
    out, rest = "", page
    while "<textarea" in rest:
        before, _, after = rest.partition("<textarea")
        tag, _, text = after.partition(">")
        out += f"{before}<textarea{tag}>"
        rest = text.removeprefix("\n")
    return out + rest


@pytest.mark.parametrize("body", ["a\nb\n", "\na\nb"])
async def test_a_form_saved_unchanged_keeps_the_body(
    db: AsyncSession, body: str
) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    made = api_body(await _create(editor, agent, http_method="POST", body=body))
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    assert check.body == body
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        fields = _posted(_as_a_browser_reads(page.text))
        assert await _save(web, check, "update", fields) == 200
    await db.refresh(check)
    assert check.body == body


@pytest.mark.parametrize("body", ["one line", "a\nb"])
async def test_a_clone_made_in_the_form_sends_the_same_body(
    db: AsyncSession, body: str
) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    made = api_body(await _create(editor, agent, http_method="POST", body=body))
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/clone-form")
        fields = [(n, v.replace("\n", "\r\n")) for n, v in _posted(page.text)]
        assert await _save(web, check, "clone", fields) == 200
    (clone,) = [
        c
        for c in await CheckCoreService.list_checks_for_agent(db, agent.id)
        if c.id != check.id
    ]
    assert clone.body == body


async def test_one_field_alone_is_judged_with_what_is_stored(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, origins=["https://api.example.test"])
    made = await _create(
        admin, agent, http_method="POST", body="{{secret:db}}", headers={"X-A": "1"}
    )
    assert made.status_code == 201, made.text
    one = f"{CHECKS}/{api_body(made)['id']}"
    for change in (
        {"headers": {"Range": "bytes=0-1"}},
        {"http_method": None},
        {"http_method": "GET"},
        {"connect_to": "192.0.2.9:443"},
    ):
        refused = await admin.patch(one, json=change)
        assert refused.status_code == 422, (change, refused.text)
    to_json = await admin.patch(
        one, json={"check_type": "json", "json_path": "a", "expected_value": "1"}
    )
    assert to_json.status_code == 200, to_json.text
    assert api_body(to_json)["body"] == "{{secret:db}}"


async def test_an_import_that_fails_quotes_no_header_value(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await _create(admin, agent)
    path = f"/api/v1/admin/agents/{agent.id}/checks/export"
    (entry,) = api_body(await admin.get(path))["checks"]
    entry = {**entry, "name": "n", "headers": {"X-K": "hunter2\r\nX: y"}}
    done = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [entry], True, actor_is_admin=True
    )
    assert done["errors"]
    assert "hunter2" not in str(done)
