"""Secrets as an agent takes a run, as an admin saves the form, and when a row is damaged."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.check_model import Check
from app.services.core.check_api_core_service import CheckApiCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_SECRETS
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.check_runs import add_agent, api, http_body, orders, token_of
from fixtures.envelope import api_body
from fixtures.factories import make_check
from sqlalchemy import text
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
SCRIPT = 'async def run_check(page):\n    return {"status": "success"}\n'


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


@pytest.mark.parametrize("saved", [False, True], ids=["control-tried", "saved"])
async def test_no_script_runs_on_an_agent_that_holds_a_kept_secret(
    db: AsyncSession, saved: bool
) -> None:
    agent = await add_agent(db, agent_name="edge", recovery_secret_hash="s")
    admin = await caller(db)
    await make_secret(admin, agent)
    await make_login(admin, agent)
    assert (await given(db, agent))["value"] == VALUE  # the agent holds it now
    body = http_body(
        agent.id,
        check_type="synthetic",
        target="https://127.0.0.1/",
        script_code=SCRIPT,
    )
    async with api() as client:
        who = await token_of(db, "admin")
        if saved:
            made = await client.post(CHECKS, json=body, headers=who)
            assert made.status_code == 201, made.text
            url = f"{CHECKS}/{api_body(made)['id']}/run"
            await client.post(url, headers=who)
        else:
            await client.post(f"{CHECKS}/test", json=body, headers=who)
        # The agent has not loaded its checks again.
        assert await orders(client, agent.id) == []


@pytest.mark.parametrize("saved", [True, False], ids=["control-saved", "tried"])
async def test_an_agent_that_takes_no_secrets_now_is_handed_none(
    db: AsyncSession, saved: bool
) -> None:
    agent = await add_agent(db, agent_name="edge", recovery_secret_hash="s")
    admin = await caller(db)
    await make_secret(admin, agent)
    body = http_body(
        agent.id, check_type="postgres", target=DATABASE, connection_string=LOGIN
    )
    async with api() as client:
        who = await token_of(db, "admin")
        if saved:
            made = api_body(await client.post(CHECKS, json=body, headers=who))
            asked = await client.post(f"{CHECKS}/{made['id']}/run", headers=who)
        else:
            asked = await client.post(f"{CHECKS}/test", json=body, headers=who)
        assert asked.status_code == 202, asked.text
        # Its server address was made plain http before it took the run.
        agent.features = [f for f in AGENT_FEATURES if f != FEATURE_SECRETS]
        await db.flush()
        assert VALUE not in str(await orders(client, agent.id))


@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_a_web_rename_after_an_address_was_taken_away(
    db: AsyncSession, role: str
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent, origins=[DATABASE, "mysql://x"]))
    made = api_body(await make_login(admin, agent))
    r = await admin.patch(f"{SECRETS}/{secret['id']}", json={"origins": ["mysql://x"]})
    assert r.status_code == 200, r.text
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    async with await _signed_in(db, role) as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        posted = _posted(page.text, None, display_name="renamed")
        assert await _save(web, check, "update", posted) == 200


@pytest.mark.parametrize("renamed", [False, True], ids=["control", "admin-renamed"])
async def test_an_editors_use_ends_when_the_secret_is_closed(
    db: AsyncSession, renamed: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent, editors_may_use=True))
    editor = await caller(db, "editor")
    made = api_body(await make_login(editor, agent, query="SELECT 'the editor''s'"))
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    if renamed:
        async with await _signed_in(db, "admin") as web:
            page = await web.get(f"/checks/{check.id}/edit-form")
            posted = _posted(page.text, None, display_name="renamed")
            assert await _save(web, check, "update", posted) == 200
    r = await admin.patch(f"{SECRETS}/{secret['id']}", json={"editors_may_use": False})
    assert r.status_code == 200, r.text
    assert (await given(db, agent))["value"] is None


@pytest.mark.parametrize(
    "query", ["SELECT 1\nFROM x", "SELECT\t1", "SELECT 1\rFROM x"], ids=repr
)
async def test_an_editor_renames_whatever_the_query(
    db: AsyncSession, query: str
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent, query=query))
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        # As a browser posts a textarea.
        posted = [
            (n, v.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n"))
            for n, v in _posted(page.text, None, display_name="renamed")
        ]
        assert await _save(web, check, "update", posted) == 200


@pytest.mark.parametrize("broken", [None, "check", "secret"])
async def test_one_undecryptable_row_costs_no_other_check(
    db: AsyncSession, broken: str | None
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    made = api_body(await make_login(admin, agent))
    db.add(
        make_check(
            agent_id=agent.id,
            display_name="ping",
            check_type="ping",
            target="198.51.100.1",
        )
    )
    await db.flush()
    if broken == "secret":
        await db.execute(
            text("UPDATE stored_secrets SET value = 'gAAAAjunk' WHERE id = :i"),
            {"i": UUID(secret["id"])},
        )
    if broken == "check":
        await db.execute(
            text("UPDATE checks SET target = 'gAAAAjunk' WHERE id = :i"),
            {"i": UUID(made["id"])},
        )
    db.expire_all()
    await db.refresh(agent)
    listed = await CheckApiCoreService.check_list_for_agent(
        db, agent.id, verified_key_hash=agent.api_key_hash, features=AGENT_FEATURES
    )
    assert "ping" in {c.check_type for c in listed.checks}


async def test_an_admins_save_allows_a_use_that_waited_for_one(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent, editors_may_use=True))
    editor = await caller(db, "editor")
    made = api_body(await make_login(editor, agent))
    await admin.patch(f"{SECRETS}/{secret['id']}", json={"editors_may_use": False})
    assert (await given(db, agent))["value"] is None
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    async with await _signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        posted = _posted(page.text, None)
        assert await _save(web, check, "update", posted) == 200
    assert (await given(db, agent))["value"] == VALUE


async def test_a_run_no_longer_allowed_says_why(db: AsyncSession) -> None:
    agent = await add_agent(db, agent_name="edge", recovery_secret_hash="s")
    admin = await caller(db)
    body = http_body(
        agent.id,
        check_type="synthetic",
        target="https://127.0.0.1/",
        script_code=SCRIPT,
    )
    async with api() as client:
        who = await token_of(db, "admin")
        asked = api_body(await client.post(f"{CHECKS}/test", json=body, headers=who))
        assert (await make_secret(admin, agent)).status_code == 201
        assert await orders(client, agent.id) == []
        read = await client.get(f"{CHECKS}/runs/{asked['id']}", headers=who)
        assert "scripts may not read" in api_body(read)["error"], read.text
