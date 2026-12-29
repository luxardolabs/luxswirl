"""One call's audit row holds at most `ROW_LENGTH` of its arguments, and says what it
left out.

Each string is cut on its own, so a call of many short ones made a row of a MiB, kept
90 days: at one token's budget, hundreds of MiB a day.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from app.core import audit_row_budget as budget
from app.mcp.server import _INPUT_SCHEMAS
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.mcp_audit_core_service import (
    MCPAuditCoreService,
    audited_arguments,
    masked_arguments,
)
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import Text, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession


def _entry(n: int) -> dict[str, Any]:
    return {
        "name": f"check-{n}",
        "check_type": "http",
        "target": "https://93.184.216.34/",
        "description": "word " * 700,
    }


def _import(count: int) -> dict[str, Any]:
    return {
        "agent_id": "0199aaaa-0000-7000-8000-000000000001",
        "checks": [_entry(n) for n in range(count)],
        "mode": "skip",
    }


def _length(arguments: dict[str, Any]) -> int:
    return len(json.dumps(arguments, ensure_ascii=False).encode())


@pytest.mark.unit
def test_a_long_list_the_tool_names_is_kept_in_part() -> None:
    kept = masked_arguments(_import(280))

    assert _length(kept) <= budget.ROW_LENGTH
    # What is small beside the list is all there, and the name of every entry.
    assert kept["agent_id"] == "0199aaaa-0000-7000-8000-000000000001"
    assert kept["mode"] == "skip"
    *entries, note = kept["checks"]
    names = [entry["name"] for entry in entries]
    assert names == [f"check-{n}" for n in range(280)]
    assert "<3500 characters>" in entries[0]["description"]
    assert budget.is_not_kept_note(note)


@pytest.mark.unit
def test_a_row_that_fits_is_kept_whole() -> None:
    kept = masked_arguments(_import(3))

    assert [entry["name"] for entry in kept["checks"]] == [
        "check-0",
        "check-1",
        "check-2",
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    "arguments",
    [
        _import(280),
        {"checks": {f"name-{n}": "v" * 50 for n in range(12_000)}},
        {f"name{n}": n for n in range(60_000)},
        {"headers": {f"X-H{n}": "v" for n in range(60_000)}},
        {"checks": [[[f"{n}" + "x" * 3000 for n in range(300)]]]},
        {"left_out": [f"headers.X-{n}" for n in range(40_000)]},
        {"tags": [f"{n}" + "\N{SNOWMAN}" * 4000 for n in range(80)]},
        {"n" * 4000 + str(n): n for n in range(200)},
    ],
    ids=["import", "names", "top", "headers", "nested", "left-out", "wide", "keys"],
)
def test_a_cut_row_reads_back_as_it_was_kept(arguments: dict[str, Any]) -> None:
    kept = masked_arguments(arguments)

    assert _length(kept) <= budget.ROW_LENGTH
    assert "<not kept: " in json.dumps(kept)
    assert masked_arguments(kept) == kept


@pytest.mark.unit
def test_very_many_names_the_tool_has_not_take_no_time() -> None:
    """Names shown alike are numbered in one pass: they held the audit's one thread
    for minutes."""
    arguments = {f"!{n:06d}": 0 for n in range(60_000)}

    began = time.perf_counter()
    kept = audited_arguments(arguments, _INPUT_SCHEMAS["list_checks"])

    assert time.perf_counter() - began < 10
    assert _length(kept) <= budget.ROW_LENGTH


@pytest.mark.integration
@pytest.mark.parametrize("role", ["admin", "viewer"], ids=["taken", "denied"])
async def test_the_stored_row_is_within_the_budget(db: AsyncSession, role: str) -> None:
    """A call the tool ran and one the gate refused alike, read back over the page."""
    _, token = await user_with_token(db, role, ["*"])
    async with mcp_http() as http:
        await McpCaller(http, token).call("import_checks", **_import(250))

    row = (await db.scalars(select(MCPToolCall))).one()
    stored = await db.scalar(
        select(func.octet_length(cast(MCPToolCall.arguments, Text)))
    )
    shown = await MCPAuditCoreService.get_call(db, row.id)

    assert stored is not None and stored <= budget.ROW_LENGTH
    assert "<not kept: " in json.dumps(row.arguments)
    assert shown is not None and shown.arguments == row.arguments
