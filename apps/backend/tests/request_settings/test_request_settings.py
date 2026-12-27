"""An http or json check's headers, body and connect_to: made, changed, shown by role,
cloned, exported and imported, and judged as a target is."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_REQUEST
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.check_runs import add_agent, api, http_body, orders, token_of
from fixtures.envelope import api_body
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    VALUE,
    caller,
    given,
    holder,
    make_secret,
    served,
)

pytestmark = pytest.mark.integration

URL = "https://api.example.test/v1"
HEADERS = {"Authorization": "Bearer literal-credential", "X-Env": "prod"}
SENT = {
    "headers": HEADERS,
    "body": '{"q": "private"}',
    "http_method": "POST",
    "connect_to": "192.0.2.5:443",
}


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _create(api: AsyncClient, agent: Agent, **fields: Any) -> Response:
    return await api.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "api",
            "check_type": "http",
            "target": URL,
            **fields,
        },
    )


async def test_they_are_kept_encrypted_and_read_by_editors_alone(
    db: AsyncSession,
) -> None:
    editor, viewer = await caller(db, "editor"), await caller(db, "viewer")
    agent = await holder(db)
    made = await _create(editor, agent, **SENT)
    assert made.status_code == 201, made.text
    one = f"{CHECKS}/{api_body(made)['id']}"

    assert {k: api_body(made)[k] for k in SENT} == SENT
    seen = api_body(await viewer.get(one))
    assert seen["headers"] == {"Authorization": "***", "X-Env": "***"}
    assert seen["body"] == "***"
    assert seen["connect_to"] == SENT["connect_to"]
    stored = str((await db.execute(text("SELECT * FROM checks"))).mappings().one())
    assert "literal-credential" not in stored
    assert "private" not in stored
    check = await served(db, agent)
    assert {k: check[k] for k in SENT} == SENT

    changed = await editor.patch(one, json={"headers": {"X-Env": "test"}, "body": None})
    assert api_body(changed)["headers"] == {"X-Env": "test"}
    assert api_body(changed)["body"] is None
    cleared = await editor.patch(one, json={"headers": {}, "connect_to": None})
    assert api_body(cleared)["headers"] is None
    assert api_body(cleared)["connect_to"] is None


@pytest.mark.parametrize(
    "bad",
    [
        {"headers": {"Host": "evil.example.test"}},
        {"headers": {"X-A": "1\r\nX-B: 2"}},
        {"headers": {"X A": "1"}},
        {"headers": {f"X-{n}": "1" for n in range(51)}},
        {"headers": {"X-A": "x" * 4097}},
        {"headers": ["X-A"]},
        {"body": "x"},
        {"body": "x", "http_method": "GET"},
        {"body": "x" * 65_537, "http_method": "POST"},
        {"connect_to": "192.0.2.5"},
        {"connect_to": "https://192.0.2.5:443"},
        {"check_type": "ping", "target": "192.0.2.5", "headers": {"X-A": "1"}},
        {"check_type": "tcp", "target": "192.0.2.5:1", "connect_to": "192.0.2.5:1"},
    ],
)
async def test_what_no_check_sends_is_refused(
    db: AsyncSession, bad: dict[str, Any]
) -> None:
    refused = await _create(await caller(db, "editor"), await holder(db), **bad)
    assert refused.status_code == 422, refused.text


async def test_connect_to_is_judged_by_the_network_rules(db: AsyncSession) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    refused = await _create(editor, agent, connect_to="169.254.169.254:80")
    assert refused.status_code == 422, refused.text
    made = api_body(await _create(editor, agent))
    changed = await editor.patch(
        f"{CHECKS}/{made['id']}", json={"connect_to": "[fe80::1]:80"}
    )
    assert changed.status_code == 422, changed.text
    assert "blocked" in changed.json()["message"]


async def test_a_change_of_method_or_type_does_not_strand_them(
    db: AsyncSession,
) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    one = f"{CHECKS}/{api_body(await _create(editor, agent, **SENT))['id']}"

    to_get = await editor.patch(one, json={"http_method": "GET"})
    assert to_get.status_code == 422, to_get.text
    ping = {"check_type": "ping", "target": "192.0.2.5"}
    retyped = await editor.patch(one, json=ping)
    assert retyped.status_code == 200, retyped.text
    back = await editor.patch(one, json={"check_type": "http", "target": URL})
    assert api_body(back)["headers"] is None


async def test_a_clone_sends_what_its_source_does(db: AsyncSession) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    one = f"{CHECKS}/{api_body(await _create(editor, agent, **SENT))['id']}"

    same = await editor.post(f"{one}/clone", json={"display_name": "same"})
    assert {k: api_body(same)[k] for k in SENT} == SENT
    bare = await editor.post(
        f"{one}/clone", json={"display_name": "bare", "headers": None, "body": None}
    )
    assert api_body(bare)["headers"] is None
    ping = await editor.post(
        f"{one}/clone",
        json={"display_name": "p", "check_type": "ping", "target": "192.0.2.5"},
    )
    assert ping.status_code == 201, ping.text


async def test_an_agent_that_cannot_send_them_is_never_given_the_check(
    db: AsyncSession,
) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    old = tuple(f for f in AGENT_FEATURES if f != FEATURE_REQUEST)
    for fields in ({"headers": HEADERS}, {"connect_to": "192.0.2.5:443"}):
        made = await _create(editor, agent, **fields)
        assert made.status_code == 201, made.text
        with pytest.raises(ValueError, match="not enough values"):
            await served(db, agent, old)
        await editor.delete(f"{CHECKS}/{api_body(made)['id']}")

    agent.features = list(old)
    await db.flush()
    refused = await _create(editor, agent, headers=HEADERS)
    assert refused.status_code == 422
    assert "Headers" in refused.json()["message"]


async def test_a_secret_in_a_header_is_held_to_its_addresses(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, origins=["https://api.example.test"])
    bearer = {"headers": {"Authorization": "Bearer {{secret:db}}"}}

    for elsewhere in (
        {"target": "https://evil.example.test/"},
        {"target": "http://api.example.test/"},
        {"target": "https://api.example.test:8443/"},
        {"target": "https://api.example.test\\@evil.example.test/"},
        {"connect_to": "192.0.2.66:443"},
        {"verify_ssl": False},
        {"headers": {**bearer["headers"], "Range": "bytes=0-1"}},
        {"headers": {"X-{{secret:db}}": "1"}},
    ):
        refused = await _create(admin, agent, **{**bearer, **elsewhere})
        assert refused.status_code == 422, (elsewhere, refused.text)

    made = await _create(admin, agent, **bearer)
    assert made.status_code == 201, made.text
    assert (await given(db, agent))["value"] == VALUE
    editor = await caller(db, "editor")
    one = f"{CHECKS}/{api_body(made)['id']}"
    for change in (
        {"target": f"{URL}/other"},
        {"connect_to": "192.0.2.66:443"},
        {"keep_failed_answer": True},
        {"assertions": [{"on": "body", "op": "contains", "value": "a"}]},
        {"headers": None},
    ):
        assert (await editor.patch(one, json=change)).status_code == 403, change
    assert (await editor.patch(one, json={"tags": ["t"]})).status_code == 200


async def test_an_export_leaves_credentials_out_unless_asked(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, origins=["https://api.example.test"])
    by_name = {"Authorization": "Bearer {{secret:db}}", "X-Key": "literal-credential"}
    made = await _create(
        admin, agent, headers=by_name, body="private", http_method="POST"
    )
    assert made.status_code == 201, made.text
    path = f"/api/v1/admin/agents/{agent.id}/checks/export"

    (entry,) = api_body(await admin.get(path))["checks"]
    assert entry["headers"] == {"Authorization": "Bearer {{secret:db}}"}
    assert entry["body"] is None
    assert entry["left_out"] == ["headers.X-Key", "body"]
    (whole,) = api_body(await admin.get(path, params={"with_credentials": True}))[
        "checks"
    ]
    assert (whole["headers"], whole["body"]) == (by_name, "private")

    async def imported(entry: dict[str, Any], *, overwrite: bool) -> dict[str, Any]:
        return await CheckTransferCoreService.bulk_import_checks(
            db, agent.id, [entry], overwrite, actor_is_admin=True
        )

    # Replacing the check it came from keeps what was left out.
    again = await imported({**entry, "description": "new"}, overwrite=True)
    assert (again["updated"], again["errors"]) == (1, [])
    check = await db.get(Check, UUID(api_body(made)["id"]))
    assert check is not None
    await db.refresh(check)
    assert (check.headers, check.body) == (by_name, "private")
    assert check.description == "new"
    # A new check has nothing to keep: it is refused, never made without them.
    alone = await imported({**entry, "name": "other"}, overwrite=False)
    assert alone["created"] == 0
    assert "left out" in alone["errors"][0]["error"]
    both = await imported({**whole, "name": "other"}, overwrite=False)
    assert (both["created"], both["errors"]) == (1, [])


async def test_the_form_shows_and_saves_them(db: AsyncSession) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    made = api_body(await _create(editor, agent, **{**SENT, "body": "a\nb"}))
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        assert "Authorization: Bearer literal-credential\nX-Env: prod" in page.text
        fields = _posted(page.text)
        assert await _save(web, check, "update", fields) == 200
        await db.refresh(check)
        assert (check.headers, check.body) == (HEADERS, "a\nb")

        edited = [
            (
                n,
                {"headers": "X-New: a:b\r\n\r\n", "body": "", "connect_to": ""}.get(
                    n, v
                ),
            )
            for n, v in fields
        ]
        assert await _save(web, check, "update", edited) == 200
        await db.refresh(check)
        assert check.headers == {"X-New": "a:b"}
        assert (check.body, check.connect_to) == (None, None)


async def test_an_mcp_client_sets_them_and_the_audit_keeps_no_value(
    db: AsyncSession,
) -> None:
    agent = await holder(db)
    _, token = await user_with_token(db, "editor", ["*"])
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        made = await mcp.ok(
            "create_check",
            agent_id=str(agent.id),
            display_name="api",
            check_type="http",
            target=URL,
            **SENT,
        )
        assert made["headers"] == HEADERS
        await mcp.ok(
            "update_check",
            check_id=made["id"],
            changes={"headers": {"X-Key": "another-credential"}, "body": "private too"},
        )
    kept = str([call.arguments for call in await db.scalars(select(MCPToolCall))])
    for value in ("literal-credential", "another-credential", "private"):
        assert value not in kept
    assert "Authorization" in kept
    assert "X-Key" in kept


async def test_a_check_that_is_tried_sends_them_too(db: AsyncSession) -> None:
    agent = await add_agent(db, recovery_secret_hash="s")
    who = await token_of(db, "editor")
    async with api() as client:
        body = http_body(agent.id, target=URL, **SENT)
        asked = await client.post(f"{CHECKS}/test", json=body, headers=who)
        assert asked.status_code == 202, asked.text
        ((run,),) = [await orders(client, agent.id)]
        assert {name: run["check"][name] for name in SENT} == SENT

        agent.features = [f for f in AGENT_FEATURES if f != FEATURE_REQUEST]
        await db.flush()
        refused = await client.post(f"{CHECKS}/test", json=body, headers=who)
        assert refused.status_code == 422
        assert "cannot send headers" in refused.json()["message"]
