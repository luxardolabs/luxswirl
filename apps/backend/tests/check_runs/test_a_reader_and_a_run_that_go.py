"""A run is read by who may read it as it ends, and a page that shows one that is gone
stops asking for it."""

from __future__ import annotations

import asyncio
import socket
import time
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.models.api_token_model import ApiToken
from app.models.check_model import Check
from app.models.user_model import User
from fixtures.check_runs import (
    CHECKS,
    FAILED,
    add_agent,
    answer,
    api,
    http_body,
    orders,
)
from fixtures.envelope import api_body
from fixtures.factories import make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.web_client import web_client_as
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

TARGET = "https://93.184.216.34/"
SECRET = "canary-answer"
SCRIPT = 'async def run_check(page):\n    return {"status": "success"}\n'


@pytest.mark.parametrize("via", ["api", "mcp"])
@pytest.mark.parametrize(
    ("reader", "change"),
    [
        ("editor", None),
        ("editor", update(User).values(role="viewer")),
        ("editor", update(User).values(is_active=False)),
        ("editor", update(ApiToken).values(revoked_at=utc_now())),
        ("another-admin", None),
        ("another-admin", update(User).values(role="editor")),
    ],
    ids=["none", "demoted", "disabled", "revoked", "an-admin", "an-admin-demoted"],
)
async def test_a_reader_who_waits_is_judged_as_the_run_ends(
    worker_db: async_sessionmaker[AsyncSession], via: str, reader: str, change: Any
) -> None:
    async with worker_db() as db:
        agent_id = (await add_agent(db)).id
        _, token = await make_mcp_token(db, "editor", ["*"])
        _, admins = await make_mcp_token(db, "admin", ["*"])
        await db.commit()
    asks = {"Authorization": f"Bearer {token}"}
    reads = admins if reader == "another-admin" else token
    async with api() as client, mcp_client(reads) as mcp:
        body = http_body(agent_id, target=TARGET, keep_failed_answer=True)
        asked = await client.post(f"{CHECKS}/test", json=body, headers=asks)
        run_id = api_body(asked)["id"]
        await orders(client, agent_id)

        async def held() -> str:
            if via == "api":
                got = await client.get(
                    f"{CHECKS}/runs/{run_id}",
                    params={"wait": 8},
                    headers={"Authorization": f"Bearer {reads}"},
                )
                return got.text
            call = {
                "name": "get_check_run",
                "arguments": {"run_id": run_id, "wait_seconds": 8},
            }
            return str(await mcp.rpc("tools/call", call))

        reading = asyncio.create_task(held())
        await asyncio.sleep(1.5)
        if change is not None:
            async with worker_db() as db:
                await db.execute(change)
                await db.commit()
        await answer(client, run_id, {**FAILED, "response_data": SECRET})
        text = await reading
    assert (SECRET in text) is (change is None), text[:600]


@pytest.mark.parametrize("gone", [False, True])
async def test_a_page_stops_asking_for_a_run_that_is_gone(
    db: AsyncSession, gone: bool
) -> None:
    agent = await add_agent(db)
    check = make_check(agent_id=agent.id, check_type="http", target=TARGET)
    db.add(check)
    await db.flush()
    async with web_client_as(db, "editor") as web, api() as client:
        await web.post(f"/checks/{check.id}/run")
        (order,) = await orders(client, agent.id)
        if gone:
            await db.execute(delete(Check).where(Check.id == check.id))
        shown = await web.get(f"/checks/runs/{order['run_id']}")
    # An error is not swapped in, and what stays goes on asking every second.
    assert shown.status_code == 200, shown.text
    assert ("no longer kept" in shown.text) is gone
    assert ("hx-trigger" in shown.text) is not gone


@pytest.mark.parametrize("lookup", [0, 3])
async def test_the_wait_counts_from_the_call(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, lookup: int
) -> None:
    """Its longest wait is under the 60 s many clients and proxies give a call."""

    real = socket.getaddrinfo

    def slow(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host != "slow.example.com":
            return real(host, *args, **kwargs)
        time.sleep(lookup)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    agent = await add_agent(db)
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        began = time.monotonic()
        await mcp.call(
            "test_check",
            http_body(agent.id, target="https://slow.example.com/", wait_seconds=4),
        )
        took = time.monotonic() - began
    assert 3.5 < took < 6, took


async def _saved(db: AsyncSession, agent_id: UUID, **fields: Any) -> UUID:
    check = make_check(
        agent_id=agent_id, **{"check_type": "http", "target": TARGET, **fields}
    )
    db.add(check)
    await db.flush()
    return check.id


@pytest.mark.parametrize("name", ["plain", "old\tname"])
async def test_an_edit_is_tried_whatever_its_name(db: AsyncSession, name: str) -> None:
    agent = await add_agent(db)
    check_id = await _saved(db, agent.id, display_name=name)
    form = {
        "check_type": "http",
        "display_name": name,
        "target": TARGET,
        "interval": "60",
        "expected_status": "200",
    }
    async with web_client_as(db, "editor") as web:
        saved = await web.post(f"/checks/{check_id}/update", data=form)
        tried = await web.post(f"/checks/{check_id}/test", data=form)
    assert (saved.status_code, tried.status_code) == (200, 200), tried.text


@pytest.mark.parametrize("sent", [SCRIPT, ""])
async def test_an_edit_with_no_script_is_tried_with_the_one_a_save_keeps(
    db: AsyncSession, sent: str
) -> None:
    agent = await add_agent(db)
    check_id = await _saved(db, agent.id, check_type="synthetic", script_code=SCRIPT)
    form = {
        "check_type": "synthetic",
        "display_name": "s",
        "target": TARGET,
        "interval": "60",
        "script_code": sent,
        "enabled": "true",
    }
    async with web_client_as(db, "admin") as web, api() as client:
        saved = await web.post(f"/checks/{check_id}/update", data=form)
        assert saved.status_code == 200, saved.text
        await web.post(f"/checks/{check_id}/run")
        (stored,) = await orders(client, agent.id)
        await answer(client, stored["run_id"], FAILED)
        tried = await web.post(f"/checks/{check_id}/test", data=form)
        assert tried.status_code == 200, tried.text
        (order,) = await orders(client, agent.id)
    scripts = [run["check"]["script_code"] for run in (stored, order)]
    assert [script.strip() for script in scripts] == [SCRIPT.strip()] * 2
