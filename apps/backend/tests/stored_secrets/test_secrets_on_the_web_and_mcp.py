"""The secrets page and the MCP tools: who reaches them, and that neither shows, nor
the audit log keeps, a value."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.mcp_tool_call_model import MCPToolCall
from app.models.stored_secret_model import StoredSecret
from checks.test_check_forms_save_what_they_show import _posted, _signed_in
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import DATABASE, VALUE, caller, holder, make_secret

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _secret(db: AsyncSession) -> StoredSecret:
    secret = await db.scalar(
        select(StoredSecret).execution_options(populate_existing=True)
    )
    assert secret is not None
    return secret


async def test_the_page_makes_and_changes_one_and_shows_no_value(
    db: AsyncSession,
) -> None:
    agent = await holder(db)
    async with await _signed_in(db, "admin") as web:
        form = {
            "name": "db",
            "secret_value": VALUE,
            "origins": f"{DATABASE}\nhttps://api.example.test",
            "agent_ids": str(agent.id),
            "description": "the monitor",
        }
        assert f'value="{agent.id}"' in (await web.get("/settings/secrets/new")).text
        made = await web.post("/settings/secrets", data=form)
        assert made.status_code == 200, made.text
        secret = await _secret(db)
        assert (secret.value, secret.editors_may_use) == (VALUE, False)
        assert secret.origins == [DATABASE, "https://api.example.test"]

        page = await web.get("/settings/secrets")
        edit = await web.get(f"/settings/secrets/{secret.id}/edit")
        for shown in (page, edit):
            assert shown.status_code == 200, shown.text
            assert "the monitor" in shown.text
            assert VALUE not in shown.text

        assert (
            await web.post(f"/settings/secrets/{secret.id}", data=form)
        ).status_code == 409  # it says nothing of what it was drawn from
        form["drawn"] = dict(_posted(edit.text))["drawn"]
        # Saved as it opened, the value left blank: nothing is widened, so no value
        # is asked for, and the one there is stays.
        kept = await web.post(
            f"/settings/secrets/{secret.id}",
            data={**form, "secret_value": "", "editors_may_use": "true"},
        )
        assert kept.status_code == 200, kept.text
        secret = await _secret(db)
        assert (secret.value, secret.editors_may_use) == (VALUE, True)
        edit = await web.get(f"/settings/secrets/{secret.id}/edit")
        form["drawn"] = dict(_posted(edit.text))["drawn"]

        refused = await web.post(
            f"/settings/secrets/{secret.id}",
            data={**form, "secret_value": VALUE, "origins": "ftp://x"},
        )
        assert refused.status_code == 422
        assert VALUE not in refused.text
        gone = await web.delete(f"/settings/secrets/{secret.id}")
        assert gone.status_code == 200


async def test_the_page_says_what_was_allowed_and_the_form_that_no_agent_is_there(
    db: AsyncSession,
) -> None:
    allowed = ("Editors may use it", "Unverified TLS", "Scripts can read it")
    admin = await caller(db)
    async with await _signed_in(db, "admin") as web:
        assert "No agent is active yet" in (await web.get("/settings/secrets/new")).text
        agent = await holder(db)
        assert "No agent is active" not in (await web.get("/settings/secrets/new")).text

        await make_secret(admin, agent, name="closed")
        page = (await web.get("/settings/secrets")).text
        assert [badge for badge in allowed if badge in page] == []
        await make_secret(
            admin,
            agent,
            name="open",
            editors_may_use=True,
            allow_unverified_tls=True,
            allow_scripts=True,
        )
        page = (await web.get("/settings/secrets")).text
        assert [badge for badge in allowed if badge in page] == list(allowed)


@pytest.mark.parametrize("role", ["editor", "viewer"])
async def test_nobody_but_an_admin_reaches_the_page(
    db: AsyncSession, role: str
) -> None:
    async with await _signed_in(db, role) as web:
        for path in ("/settings/secrets", "/settings/secrets/new"):
            assert (await web.get(path)).status_code == 307
        assert (await web.post("/settings/secrets", data={})).status_code == 303
    assert await db.scalar(select(StoredSecret)) is None


async def test_a_check_form_offers_the_names_its_reader_may_use(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, name="for-all", editors_may_use=True)
    await make_secret(admin, agent, name="for-admins")

    async with await _signed_in(db, "editor") as web:
        form = (await web.get("/checks/create-form")).text
        assert "Secrets you may use: for-all<" in form
    async with await _signed_in(db, "admin") as web:
        form = (await web.get("/checks/create-form")).text
        assert "Secrets you may use: for-admins, for-all<" in form


async def test_the_tools_keep_the_value_out_of_answers_and_the_audit(
    db: AsyncSession,
) -> None:
    agent = await holder(db)
    _, token = await user_with_token(db, "admin", ["*"])
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        made = await mcp.ok(
            "create_secret",
            name="db",
            secret_value=VALUE,
            origins=[DATABASE],
            agent_ids=[str(agent.id)],
        )
        listed = await mcp.ok("list_secrets")
        read = await mcp.ok("get_secret", entry_id=made["id"])
        changed = await mcp.ok(
            "update_secret",
            entry_id=made["id"],
            changes={"secret_value": "another-value-2"},
        )
        for answer in (made, listed, read, changed):
            assert VALUE not in str(answer)
            assert "another-value-2" not in str(answer)
        await mcp.ok("delete_secret", entry_id=made["id"])

    calls = (await db.scalars(select(MCPToolCall))).all()
    kept = {call.tool_name: call.arguments for call in calls}
    assert VALUE not in str(kept)
    assert "another-value-2" not in str(kept)
    # It still says which secret, and where it goes.
    assert kept["create_secret"]["name"] == "db"
    assert kept["create_secret"]["origins"][0].startswith(DATABASE)
    assert kept["update_secret"]["entry_id"] == made["id"]
    assert (await _exists(db)) is None


async def _exists(db: AsyncSession) -> StoredSecret | None:
    return await db.scalar(select(StoredSecret))
