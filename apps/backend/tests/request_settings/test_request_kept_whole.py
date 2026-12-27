"""What the server keeps, shows and refuses of a check's request."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.check_model import Check
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_REQUEST
from fixtures.envelope import api_body
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from request_settings.test_request_settings import SENT, _create
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import CHECKS, caller, holder, served

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


@pytest.mark.parametrize("body", ['{"query": {}}', '{}\n{"query": {}}\n', "  a"])
@pytest.mark.parametrize("how", ["create", "update"])
async def test_a_body_is_stored_as_it_is_sent(
    db: AsyncSession, body: str, how: str
) -> None:
    """An Elasticsearch `_msearch` or `_bulk` body must end with its line break."""
    editor, agent = await caller(db, "editor"), await holder(db)
    first = body if how == "create" else "x"
    made = api_body(await _create(editor, agent, http_method="POST", body=first))
    if how == "update":
        await editor.patch(f"{CHECKS}/{made['id']}", json={"body": body})
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    await db.refresh(check)
    assert check.body == body


@pytest.mark.parametrize(
    "address",
    [
        "2852039166:80",
        "0xa9fea9fe:80",
        "[::ffff:169.254.169.254]:80",
        "[64:ff9b::a9fe:a9fe]:80",
        "169.254.169.254.:80",
    ],
)
async def test_no_spelling_of_the_metadata_address_is_saved(
    db: AsyncSession, address: str
) -> None:
    refused = await _create(
        await caller(db, "editor"), await holder(db), connect_to=address
    )
    assert refused.status_code == 422, refused.text


async def test_a_viewer_reads_no_value_by_any_way(db: AsyncSession) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    made = api_body(await _create(editor, agent, **SENT))
    viewer = await caller(db, "viewer")
    texts = [
        (await viewer.get(CHECKS)).text,
        (await viewer.get(f"{CHECKS}/{made['id']}")).text,
        (await viewer.get(f"{CHECKS}/{made['id']}/dependents")).text,
    ]
    assert "Authorization" in texts[0]
    assert (
        await viewer.post(f"{CHECKS}/{made['id']}/clone", json={})
    ).status_code == 403
    _, token = await user_with_token(db, "viewer", ["*"])
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        texts.append((await mcp.call("list_checks"))[1])
        texts.append((await mcp.call("get_check", check_id=made["id"]))[1])
    for each in texts:
        assert "literal-credential" not in each
        assert "private" not in each


async def test_a_check_does_not_move_to_an_agent_that_cannot_send_it(
    db: AsyncSession,
) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    old = await holder(db, "old")
    old.features = [f for f in AGENT_FEATURES if f != FEATURE_REQUEST]
    await db.flush()
    made = api_body(await _create(editor, agent, **SENT))
    moved = await editor.patch(f"{CHECKS}/{made['id']}", json={"agent_id": str(old.id)})
    cloned = await editor.post(
        f"{CHECKS}/{made['id']}/clone",
        json={"display_name": "c", "agent_id": str(old.id)},
    )
    assert (moved.status_code, cloned.status_code) == (422, 422), (
        moved.text,
        cloned.text,
    )


async def test_a_body_reaches_the_agent_and_an_export_as_it_was_sent(
    db: AsyncSession,
) -> None:
    body = '{}\n{"query": {}}\n'
    admin, agent = await caller(db), await holder(db)
    made = api_body(await _create(admin, agent, http_method="POST", body=body))
    assert made["body"] == body
    assert (await served(db, agent))["body"] == body
    path = f"/api/v1/admin/agents/{agent.id}/checks/export?with_credentials=true"
    (entry,) = api_body(await admin.get(path))["checks"]
    assert entry["body"] == body
    again = {**entry, "body": f"\n{body}"}
    done = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [again], True, actor_is_admin=True
    )
    assert done["errors"] == []
    db.expire_all()
    await db.refresh(agent)
    assert (await served(db, agent))["body"] == f"\n{body}"
