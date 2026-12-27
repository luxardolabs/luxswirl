"""A check run once because someone asked is judged, and given its secrets, as a saved
one is; what waits for its agent, and what is answered, holds no value."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import settings
from app.models.agent_model import Agent
from app.models.check_run_model import CheckRun
from fixtures.check_runs import (
    CHECKS,
    PASSED,
    add_agent,
    answer,
    api,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import DATABASE, LOGIN, SECRETS, VALUE, caller, make_secret

pytestmark = pytest.mark.integration

SCRIPT = 'async def run_check(page):\n    return {"status": "success"}\n'


@pytest.fixture(autouse=True)
def _auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)


async def _try(
    client: AsyncClient, agent: Agent, who: dict[str, str], **fields: Any
) -> Response:
    body = {
        "check_type": "postgres",
        "target": DATABASE,
        "connection_string": LOGIN,
        **fields,
    }
    return await client.post(
        f"{CHECKS}/test", json=http_body(agent.id, **body), headers=who
    )


async def test_an_unsaved_check_is_held_to_what_a_save_is(db: AsyncSession) -> None:
    agent = await add_agent(db, agent_name="edge", recovery_secret_hash="s")
    admin, editor = await token_of(db, "admin"), await token_of(db, "editor")
    narrow = await token_of(db, "admin", ["*:read", "*:write"])
    made = await make_secret(await caller(db), agent)
    async with api() as client:
        for who in (editor, narrow):
            refused = await _try(client, agent, who)
            assert refused.status_code == 403, refused.text
        elsewhere = LOGIN.replace("db.example.test", "evil.example.test")
        away = await _try(client, agent, admin, connection_string=elsewhere)
        assert away.status_code == 422, away.text

        asked = await _try(client, agent, admin)
        assert asked.status_code == 202, asked.text
        waiting = await db.scalar(select(CheckRun))
        assert waiting is not None
        assert VALUE not in str(waiting.body)
        ((run,),) = [await orders(client, agent.id)]
        assert run["check"]["connection_string"] == LOGIN
        assert run["check"]["secrets"][0]["value"] == VALUE
        assert "asked_as_admin" not in run["check"]
        shown = await client.get(f"{CHECKS}/runs/{run['run_id']}", headers=admin)
        assert shown.status_code == 200, shown.text
        assert VALUE not in shown.text

        assert (await answer(client, run["run_id"], PASSED)).is_success

        # Narrowed while a run waits, it is withheld as the agent takes the run.
        assert (await _try(client, agent, admin)).status_code == 202
        one = f"{SECRETS}/{api_body(made)['id']}"
        moved = {"origins": ["postgresql://new.example.test"], "secret_value": VALUE}
        assert (await (await caller(db)).patch(one, json=moved)).status_code == 200
        ((late,),) = [await orders(client, agent.id)]
        assert late["check"]["secrets"][0]["value"] is None


async def test_a_saved_check_run_now_is_given_what_its_schedule_is(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db, agent_name="edge", recovery_secret_hash="s")
    admin = await caller(db)
    await make_secret(admin, agent)
    saved = await admin.post(
        CHECKS,
        json=http_body(
            agent.id,
            check_type="postgres",
            target=DATABASE,
            connection_string=LOGIN,
        ),
    )
    assert saved.status_code == 201, saved.text
    async with api() as client:
        # An editor runs it as the admin set it.
        asked = await client.post(
            f"{CHECKS}/{api_body(saved)['id']}/run",
            headers=await token_of(db, "editor"),
        )
        assert asked.status_code == 202, asked.text
        ((run,),) = [await orders(client, agent.id)]
        assert run["check"]["secrets"][0]["value"] == VALUE


async def test_no_script_is_tried_where_a_secret_is_kept_from_scripts(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db, agent_name="edge", recovery_secret_hash="s")
    admin = await token_of(db, "admin")
    script = {
        "check_type": "synthetic",
        "target": "https://127.0.0.1/",
        "connection_string": None,
        "script_code": SCRIPT,
    }
    async with api() as client:
        assert (await _try(client, agent, admin, **script)).status_code == 202
        made = await make_secret(await caller(db), agent)
        assert made.status_code == 201, made.text
        # The one that waits is not handed over, and another is refused.
        assert await orders(client, agent.id) == []
        refused = await _try(client, agent, admin, **script)
        assert refused.status_code == 422, refused.text
        assert "scripts" in refused.json()["message"]
