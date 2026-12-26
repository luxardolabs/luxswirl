"""Running a check when asked is an editor's, and a synthetic one, which is code, an
admin's whose token grants checks:admin, by every path; a run is its asker's to read."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.models.check_run_model import CheckRun
from app.models.user_model import User
from fixtures.check_runs import (
    CHECKS,
    add_agent,
    api,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.factories import make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SCRIPT = 'async def run_check(page):\n    return {"status": "success"}\n'
READ_WRITE = ["*:read", "*:write"]


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with api() as c:
        yield c


def _synthetic(agent_id: Any, script: str = SCRIPT) -> dict[str, Any]:
    return http_body(agent_id, check_type="synthetic", script_code=script)


async def _runs(db: AsyncSession) -> int:
    return (await db.scalar(select(func.count()).select_from(CheckRun))) or 0


async def test_a_viewer_and_a_read_token_run_nothing(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    for who in (await token_of(db, "viewer"), await token_of(db, "admin", ["*:read"])):
        tried = await client.post(
            f"{CHECKS}/test", json=http_body(agent.id), headers=who
        )
        ran = await client.post(f"{CHECKS}/{check.id}/run", headers=who)
        assert (tried.status_code, ran.status_code) == (403, 403)
    async with web_client_as(db, "viewer") as web:
        await web.post("/checks/test", data=http_body(agent.id))
        await web.post(f"/checks/{check.id}/run")
    assert await _runs(db) == 0


@pytest.mark.parametrize(
    ("role", "scopes"),
    [("editor", ["*"]), ("admin", READ_WRITE)],
    ids=["an-editor", "an-admins-read-and-write-token"],
)
async def test_a_synthetic_check_is_an_admins_to_run(
    db: AsyncSession, client: AsyncClient, role: str, scopes: list[str]
) -> None:
    agent = await add_agent(db)
    check = make_check(
        agent_id=agent.id, check_type="synthetic", script_code=SCRIPT, enabled=False
    )
    db.add(check)
    await db.flush()
    who = await token_of(db, role, scopes)
    tried = await client.post(f"{CHECKS}/test", json=_synthetic(agent.id), headers=who)
    ran = await client.post(f"{CHECKS}/{check.id}/run", headers=who)
    assert (tried.status_code, ran.status_code) == (403, 403)

    _, token = await make_mcp_token(db, role, scopes)
    async with mcp_client(token) as mcp:
        assert "admin" in await mcp.refused(
            "test_check", {**_synthetic(agent.id), "wait_seconds": 0}
        )
        assert "admin" in await mcp.refused(
            "run_check_now", {"check_id": str(check.id), "wait_seconds": 0}
        )
    if role == "editor":
        async with web_client_as(db, role) as web:
            form = await web.post(
                "/checks/test", data=_synthetic(agent.id) | {"timeout_seconds": "9"}
            )
            panel = await web.post(f"/checks/{check.id}/run")
        assert (form.status_code, panel.status_code) == (403, 403)
    assert await _runs(db) == 0


async def test_an_admins_script_is_validated_and_handed_over(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    admin = await token_of(db, "admin")
    refused = await client.post(
        f"{CHECKS}/test",
        json=_synthetic(agent.id, "import subprocess\n" + SCRIPT),
        headers=admin,
    )
    assert refused.status_code == 422, refused.text
    assert await _runs(db) == 0

    taken = await client.post(
        f"{CHECKS}/test", json=_synthetic(agent.id), headers=admin
    )
    assert taken.status_code == 202, taken.text
    (order,) = await orders(client, agent.id)
    assert order["check"]["script_code"].strip() == SCRIPT.strip()


@pytest.mark.parametrize("now", [{"role": "editor"}, {"is_active": False}])
async def test_who_asked_is_judged_again_as_the_agent_takes_it(
    db: AsyncSession, client: AsyncClient, now: dict[str, Any]
) -> None:
    agent = await add_agent(db)
    run = api_body(
        await client.post(
            f"{CHECKS}/test",
            json=_synthetic(agent.id),
            headers=await token_of(db, "admin"),
        )
    )
    await db.execute(update(User).values(**now))
    assert await orders(client, agent.id) == []
    other = await token_of(db, "admin")
    ended = api_body(await client.get(f"{CHECKS}/runs/{run['id']}", headers=other))
    assert ended["status"] == "failed" and "may no longer" in ended["error"]


async def test_a_run_is_read_by_its_asker_and_an_admin(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    asker = await token_of(db, "editor")
    run = api_body(
        await client.post(f"{CHECKS}/test", json=http_body(agent.id), headers=asker)
    )
    url = f"{CHECKS}/runs/{run['id']}"
    codes = [
        (await client.get(url, headers=who)).status_code
        for who in (
            asker,
            await token_of(db, "admin"),
            await token_of(db, "editor"),
            await token_of(db, "viewer"),
        )
    ]
    assert codes == [200, 200, 404, 403]
