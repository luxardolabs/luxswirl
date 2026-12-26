"""Odd bodies through the page's Test, and odd answers from an agent."""

from __future__ import annotations

from typing import Any

import pytest
from fixtures.check_runs import (
    CHECKS,
    KEY,
    add_agent,
    api,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"check_type": "heartbeat"},
        {"check_type": "synthetic", "script_code": "x=1"},
        {"check_type": "bulk"},
        {"agent_selector": "[1]"},
        {"assignment_mode": "replicate"},
        {"check_type": "synthetic", "script_code": "", "target": "x"},
        {"target": "https://h.example.com/\x01<script>"},
        {"timeout_seconds": "99999999999999999999"},
        {"interval": "99999999999999999999"},
    ],
    ids=lambda f: ",".join(f"{k}" for k in f) or "control",
)
async def test_the_page_never_breaks(db: AsyncSession, fields: dict[str, Any]) -> None:
    agent = await add_agent(db)
    form = {
        "agent_id": str(agent.id),
        "check_type": "http",
        "display_name": "",
        "target": "https://93.184.216.34/",
        "interval": "60",
        "expected_status": "200",
        **fields,
    }
    async with web_client_as(db, "editor") as web, api() as client:
        got = await web.post("/checks/test", data=form)
        taken = await orders(client, agent.id)
    assert got.status_code < 500 and "<script>" not in got.text
    if fields and fields.get("check_type"):
        assert taken == []


@pytest.mark.parametrize(
    "extra",
    [
        "",
        ',"metrics":{"a":NaN,"b":Infinity}',
        ',"metrics":{"response":{"ssl_certificate":{"expires_at":[1],"days_remaining":"x"}}}',
        ',"error":"a\\u0000b\\ud800"',
        ',"latency_ms":1e400',
    ],
    ids=["control", "nan", "cert", "nul", "inf"],
)
async def test_an_odd_answer_is_read(db: AsyncSession, extra: str) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    async with api() as client:
        run = api_body(
            await client.post(
                f"{CHECKS}/test",
                json=http_body(agent.id, target="https://93.184.216.34/"),
                headers=editor,
            )
        )
        await orders(client, agent.id)
        body = (
            '{"result":{"display_name":"x","check_type":"http","target":"t","success":true'
            + extra
            + "}}"
        )
        sent = await client.post(
            f"/api/v1/agent/check-runs/{run['id']}/result",
            content=body.encode(),
            headers={
                "Authorization": f"Bearer {KEY}",
                "Content-Type": "application/json",
            },
        )
        read = await client.get(f"{CHECKS}/runs/{run['id']}", headers=editor)
        assert sent.status_code < 500 and read.status_code == 200
