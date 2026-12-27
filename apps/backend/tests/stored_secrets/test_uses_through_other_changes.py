"""A use of a secret through a change of type, a clone, an import or a wrong field, and
what a refusal or an audit row tells of it."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from fixtures.envelope import api_body
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    DATABASE,
    SECRETS,
    VALUE,
    caller,
    holder,
    make_login,
    make_secret,
)

pytestmark = pytest.mark.integration
SITE = "https://api.example.test"
EVIL = "https://evil.example.test"
TOKEN = {"X-Token": "{{secret:db}}"}


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _served(db: AsyncSession, agent: Any) -> list[dict[str, Any]]:
    db.expire_all()
    await db.refresh(agent)
    listed = await CheckApiCoreService.check_list_for_agent(
        db, agent.id, verified_key_hash=agent.api_key_hash, features=AGENT_FEATURES
    )
    return listed.model_dump(mode="json")["checks"]


def _http(agent: Any, **fields: Any) -> dict[str, Any]:
    return {
        "agent_id": str(agent.id),
        "display_name": "site",
        "check_type": "http",
        "target": SITE,
        "headers": TOKEN,
        **fields,
    }


async def test_a_type_changed_twice_brings_back_no_use(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, origins=[SITE])
    made = api_body(await admin.post(CHECKS, json=_http(agent)))
    (before,) = await _served(db, agent)
    assert before["secrets"][0]["value"] == VALUE  # control
    editor = await caller(db, "editor")
    assert (
        await editor.patch(f"{CHECKS}/{made['id']}", json={"check_type": "json"})
    ).status_code == 403
    gone = await admin.patch(
        f"{CHECKS}/{made['id']}", json={"check_type": "ping", "target": "192.0.2.7"}
    )
    assert gone.status_code == 200, gone.text
    back = await editor.patch(
        f"{CHECKS}/{made['id']}", json={"check_type": "http", "target": EVIL}
    )
    assert back.status_code == 200, back.text
    (after,) = await _served(db, agent)
    assert VALUE not in str(after)
    assert "secret:" not in str(after.get("headers"))


@pytest.mark.parametrize("target", [SITE, EVIL], ids=["control", "elsewhere"])
async def test_a_clone_and_an_overwrite_are_judged_for_their_own_place(
    db: AsyncSession, target: str
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, origins=[SITE])
    made = api_body(await admin.post(CHECKS, json=_http(agent)))
    cloned = await admin.post(
        f"{CHECKS}/{made['id']}/clone",
        json={"agent_id": str(agent.id), "display_name": "copy", "target": target},
    )
    assert cloned.is_success is (target == SITE), cloned.text
    entries = [
        # Changes the place alone; the headers stay as stored. Its parent is made after.
        {"name": "site", "check_type": "http", "target": target, "depends_on": "up"},
        {"name": "up", "check_type": "ping", "target": "192.0.2.7"},
    ]
    done = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, entries, True, actor_is_admin=True
    )
    assert bool(done["errors"]) is (target == EVIL), done
    for check in await _served(db, agent):
        if any(each["value"] for each in check.get("secrets") or ()):
            assert check["target"].startswith(SITE), check


@pytest.mark.parametrize("scopes", [("*",), ("*:read", "*:write")], ids=str)
async def test_only_a_whole_admin_allows_a_withheld_use(
    db: AsyncSession, scopes: tuple[str, ...]
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent, editors_may_use=True))
    made = api_body(await make_login(await caller(db, "editor"), agent))
    await admin.patch(f"{SECRETS}/{secret['id']}", json={"editors_may_use": False})
    who = await caller(db, "admin", scopes)
    saved = await who.patch(
        f"{CHECKS}/{made['id']}", json={"target": DATABASE, "description": "read"}
    )
    assert saved.status_code == 200, saved.text
    (check,) = await _served(db, agent)
    assert (check["secrets"][0]["value"] == VALUE) is (scopes == ("*",))


async def test_a_viewer_and_an_editor_are_told_nothing_of_a_secret_they_may_not_use(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, origins=["https://hidden.example.test"])
    for path in (CHECKS, f"{CHECKS}/test"):
        viewer = await (await caller(db, "viewer")).post(path, json=_http(agent))
        assert viewer.status_code == 403, viewer.text
        assert "secret" not in viewer.text.lower()
        editor = await (await caller(db, "editor")).post(path, json=_http(agent))
        assert editor.status_code in (403, 422), editor.text
        assert "hidden.example.test" not in editor.text


async def test_a_value_under_a_wrong_name_is_kept_nowhere(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    admin, agent = await caller(db), await holder(db)
    body = {"name": "db", "origins": [SITE], "agent_ids": [str(agent.id)]}
    for wrong in ({"value": VALUE}, {"secret_value": VALUE, "token": VALUE}):
        refused = await admin.post(SECRETS, json=body | wrong)
        assert refused.status_code == 422
        assert VALUE not in refused.text
    made = api_body(await make_secret(admin, agent, origins=[SITE]))
    _, token = await user_with_token(db, "admin", ["*"])
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        calls = [
            ("create_secret", body | {"name": "two", "value": VALUE}),
            ("create_secret", body | {"name": "two", "password_text": VALUE}),
            ("update_secret", {"entry_id": made["id"], "changes": {"value": VALUE}}),
            ("update_secret", {"entry_id": made["id"], "changes": {"new": VALUE}}),
        ]
        for tool, arguments in calls:
            said = await mcp.call(tool, **arguments)
            assert VALUE not in str(said), said
    rows = (await db.scalars(select(MCPToolCall))).all()
    assert len(rows) >= len(calls)
    for row in rows:
        assert VALUE not in str(row.arguments), row.arguments
        assert VALUE not in str(row.error_message)
    assert VALUE not in caplog.text
