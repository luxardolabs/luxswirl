"""A stored secret as its form, its selectors and an agent held out meet it."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from checks.test_check_forms_save_what_they_show import _posted, _signed_in
from fixtures.envelope import api_body
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    DATABASE,
    SECRETS,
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


@pytest.mark.parametrize("meanwhile", [False, True], ids=["control", "taken-away"])
async def test_a_value_typed_in_an_open_form_brings_back_no_address(
    db: AsyncSession, meanwhile: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(
        await make_secret(admin, agent, origins=[DATABASE, "postgresql://old.test"])
    )
    one = f"{SECRETS}/{secret['id']}"
    async with await _signed_in(db, "admin") as web:
        page = await web.get(f"/settings/secrets/{secret['id']}/edit")
        if meanwhile:
            r = await admin.patch(one, json={"origins": [DATABASE]})
            assert r.status_code == 200, r.text
        data: dict[str, list[str]] = {}
        for name, value in _posted(page.text, None, secret_value="a-new-value-1"):
            data.setdefault(name, []).append(value)
        await web.post(f"/settings/secrets/{secret['id']}", data=data)
    after = api_body(await admin.get(one))["origins"]
    assert after == ([DATABASE] if meanwhile else [DATABASE, "postgresql://old.test"])


@pytest.mark.parametrize("tag", ["named", "unnamed"])
async def test_an_editor_spreads_a_closed_check_only_to_agents_the_secret_names(
    db: AsyncSession, tag: str
) -> None:
    admin, editor = await caller(db), await caller(db, "editor")
    agent = await holder(db, "a", tags=["named"], approval_status="active")
    await holder(db, "b", tags=["unnamed"], approval_status="active")
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent))
    answer = await editor.patch(
        f"{CHECKS}/{made['id']}",
        json={"assignment_mode": "replicate", "agent_selector": {"tags": [tag]}},
    )
    assert answer.status_code == (200 if tag == "named" else 422), answer.text


async def test_an_agent_held_out_then_admitted_is_given_it_again(
    db: AsyncSession,
) -> None:
    admin, editor = await caller(db), await caller(db, "editor")
    agent = await holder(db)
    await make_secret(admin, agent)
    await make_login(admin, agent)
    base = f"/api/v1/admin/agents/{agent.id}"
    for there, back in (("pause", "resume"), ("disable", "enable")):
        r = await editor.post(f"{base}/{there}")
        assert r.status_code == 200, r.text
        r = await editor.post(f"{base}/{back}")
        assert r.status_code == 200, r.text
        await db.refresh(agent)
        assert (await given(db, agent))["value"]
    r = await editor.post(f"{base}/key/regenerate")
    assert r.status_code in (200, 201), r.text
    await db.refresh(agent)
    assert (await given(db, agent))["value"] is None
