"""What the MCP server does with a message no tool can be run for: it answers in words a
client can read, leaves an audit row, and writes nothing of what was sent to the log."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from app.core import rate_limit
from app.core.library_log import hold_library_lines
from app.crud.mcp_tool_call_crud import MCPToolCallCRUD
from app.mcp.server import MCP_MAX_BODY
from app.models.mcp_tool_call_model import MCPToolCall
from fixtures.mcp_wire import mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# Shaped like no credential the redactor knows, and like a tool's name.
SECRET = "Plantedvalue4815"
# No line of a refused message is longer, whatever its length.
LINE_BOUND = 2_000


class _Lines(logging.Handler):
    """Every record as it was made, its fields and traceback with it: the text the
    log's own redactor has not seen yet."""

    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        fields = {k: v for k, v in vars(record).items() if k not in ("msg", "args")}
        self.lines.append(f"{logging.Formatter().format(record)} {fields}")


@pytest.fixture(params=[logging.INFO, logging.DEBUG], ids=["info", "debug"])
def lines(request: pytest.FixtureRequest) -> Iterator[list[str]]:
    handler = _Lines()
    root = logging.getLogger()
    before = root.level
    root.setLevel(request.param)
    root.addHandler(handler)
    hold_library_lines()
    try:
        yield handler.lines
    finally:
        root.removeHandler(handler)
        root.setLevel(before)


async def _rows(db: AsyncSession) -> list[MCPToolCall]:
    db.expire_all()
    return list((await db.scalars(select(MCPToolCall))).all())


async def _sent(token: str, body: bytes, **headers: str) -> httpx.Response:
    async with mcp_http() as http:
        return await http.post(
            "/mcp/",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
            content=body,
        )


def _message(**parts: Any) -> bytes:
    return json.dumps({"jsonrpc": "2.0", **parts}).encode()


def _call(name: object, arguments: object, **parts: Any) -> bytes:
    params = {"name": name, "arguments": arguments}
    return _message(method="tools/call", params=params, **parts)


_GOOD = {"search": SECRET}
_DEEP = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"whoami","arguments":{"a":%s"%s"%s}}}'

# Each message, the HTTP status and JSON-RPC code it is answered with, and the name its
# audit row is kept under.
REFUSED: dict[str, tuple[bytes, int, int, str]] = {
    "no id": (_call("list_checks", _GOOD), 400, -32600, "list_checks"),
    "null id": (_call("list_checks", _GOOD, id=None), 400, -32600, "list_checks"),
    "list arguments": (
        _call("list_checks", [SECRET], id=1),
        200,
        -32602,
        "list_checks",
    ),
    "text arguments": (_call("list_checks", SECRET, id=1), 200, -32602, "list_checks"),
    "no tool": (
        _message(id=1, method="tools/call", params={"arguments": _GOOD}),
        200,
        -32602,
        "message:tools/call",
    ),
    "name is a list": (_call([SECRET], {}, id=1), 200, -32602, "message:tools/call"),
    "no method": (_message(id=1, params=_GOOD), 400, -32600, "message:unread"),
    "unknown method": (
        _message(id=1, method=f"tools/{SECRET}", params=_GOOD),
        200,
        -32601,
        "message:unknown",
    ),
    "unknown method, no id": (
        _message(method=SECRET, params=_GOOD),
        400,
        -32600,
        "message:unknown",
    ),
    "text params": (
        _message(id=1, method="tools/call", params=SECRET),
        400,
        -32600,
        "message:unread",
    ),
    "deep nest": (
        _DEEP % (b"[" * 2_000, SECRET.encode(), b"]" * 2_000),
        200,
        -32602,
        "whoami",
    ),
    "deeper nest": (
        _DEEP % (b"[" * 400_000, SECRET.encode(), b"]" * 400_000),
        400,
        -32700,
        "message:unread",
    ),
    "batch": (
        b"[" + _call("list_checks", _GOOD, id=1) + b"]",
        400,
        -32600,
        "message:unread",
    ),
    "huge text id": (
        _call("whoami", {}, id=SECRET * 50_000),
        400,
        -32600,
        "whoami",
    ),
    "huge number id": (
        b'{"jsonrpc":"2.0","id":'
        + b"9" * 100_000
        + b',"method":"'
        + SECRET.encode()
        + b'"}',
        400,
        -32700,
        "message:unread",
    ),
    "surrogate for a method": (
        _message(id=1, method=f"\ud800{SECRET}"),
        200,
        -32601,
        "message:unknown",
    ),
    **{
        f"lone surrogate for an id, {kept_as}": (
            _message(id=f"\ud800{SECRET}", method=method, params=params),
            400,
            -32600,
            kept_as,
        )
        for method, params, kept_as in (
            ("no/such", {}, "message:unknown"),
            ("ping", {}, "message:ping"),
            ("tools/call", {"name": "whoami"}, "whoami"),
            ("tools/call", {"arguments": _GOOD}, "message:tools/call"),
        )
    },
    # The protocol has these methods and this server answers none of them.
    **{
        method: (
            _message(id=1, method=method, params=params),
            200,
            -32601,
            f"message:{method}",
        )
        for method, params in {
            "logging/setLevel": {"level": "debug"},
            "resources/subscribe": {"uri": f"luxswirl://{SECRET}"},
            "resources/unsubscribe": {"uri": f"luxswirl://{SECRET}"},
            "completion/complete": {
                "ref": {"type": "ref/prompt", "name": SECRET},
                "argument": {"name": SECRET, "value": SECRET},
            },
            "tasks/list": {},
            "tasks/get": {"taskId": SECRET},
        }.items()
    },
    "name of 900,000 characters": (
        _call(SECRET + "n" * 900_000, {}, id=1),
        200,
        -32602,
        "message:tools/call",
    ),
    "prompt name of 900,000 characters": (
        _message(id=1, method="prompts/get", params={"name": SECRET + "n" * 900_000}),
        200,
        -32602,
        "message:prompts/get",
    ),
    "address of 900,000 characters": (
        _message(
            id=1,
            method="resources/read",
            params={"uri": f"luxswirl://checks/{SECRET}{'n' * 900_000}"},
        ),
        200,
        -32602,
        "message:resources/read",
    ),
    "no address": (
        _message(id=1, method="resources/read", params={"uri": SECRET}),
        200,
        -32602,
        "message:resources/read",
    ),
    "not JSON": (b'{"jsonrpc": ' + SECRET.encode(), 400, -32700, "message:unread"),
    "not text": (b"\xff\xfe\xfd" + SECRET.encode(), 400, -32700, "message:unread"),
    "nothing": (b"", 400, -32700, "message:unread"),
    "an answer nobody asked for": (
        _message(id=SECRET, result={"a": SECRET}),
        400,
        -32600,
        "message:unread",
    ),
    "an error nobody asked for": (
        _message(id=SECRET, error={"code": 1, "message": SECRET}),
        400,
        -32600,
        "message:unread",
    ),
    "cancelled without saying what": (
        _message(method="notifications/cancelled", params={"requestId": [SECRET]}),
        400,
        -32602,
        "message:notifications/cancelled",
    ),
}


@pytest.mark.parametrize("shape", REFUSED)
async def test_a_message_that_cannot_be_read_is_answered_audited_and_not_logged(
    db: AsyncSession, lines: list[str], shape: str
) -> None:
    body, status, code, kept_as = REFUSED[shape]
    user, token = await user_with_token(db, "viewer", ["*:read"])
    token_user = user.id

    response = await _sent(token, body)

    assert response.status_code == status, response.text[:500]
    answer = response.json()
    assert answer["jsonrpc"] == "2.0"
    assert answer["error"]["code"] == code
    assert answer["error"]["message"]
    assert SECRET not in response.text
    assert len(response.text) < LINE_BOUND
    if status == 200:
        assert answer["id"] == 1

    [row] = await _rows(db)
    assert (row.tool_name, row.success, row.user_id) == (kept_as, False, token_user)
    assert row.api_token_id is not None
    assert row.error_message
    assert SECRET not in f"{row.tool_name} {row.arguments} {row.error_message}"

    assert [line for line in lines if SECRET in line] == []
    assert max(map(len, lines), default=0) < LINE_BOUND


async def test_the_transport_s_own_refusal_leaves_a_row(
    db: AsyncSession, lines: list[str]
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    response = await _sent(
        token, _call("whoami", {}, id=1), **{"Content-Type": f"text/{SECRET}"}
    )

    assert response.status_code == 400
    [row] = await _rows(db)
    assert (row.tool_name, row.success) == ("whoami", False)
    assert row.error_message == "Not read: HTTP 400"
    assert [line for line in lines if SECRET in line] == []


@pytest.mark.parametrize(
    ("body", "status", "content_type"),
    [
        (b"not json", 400, "application/json"),
        (b"x" * (MCP_MAX_BODY + 1), 413, "application/json"),
        (_call("whoami", {}, id=1), 400, "text/plain"),
    ],
    ids=["unread", "too long", "by the transport"],
)
async def test_a_refusal_s_row_counts_from_when_the_request_came_in(
    db: AsyncSession, body: bytes, status: int, content_type: str
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    async def slowly() -> AsyncIterator[bytes]:
        await asyncio.sleep(0.2)
        yield body

    async with mcp_http() as http:
        response = await http.post(
            "/mcp/",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": content_type,
                "Accept": "application/json, text/event-stream",
            },
            content=slowly(),
        )

    assert response.status_code == status
    [row] = await _rows(db)
    assert row.duration_ms >= 200


@pytest.mark.parametrize(
    "header",
    ["X-Request-ID", "Mcp-Protocol-Version", "Mcp-Session-Id", "Accept", "traceparent"],
)
async def test_a_header_is_in_no_line(
    db: AsyncSession, lines: list[str], header: str
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    await _sent(token, _call("no_such_tool", {}, id=1), **{header: SECRET})

    assert len(await _rows(db)) == 1
    assert [line for line in lines if SECRET in line] == []


async def test_no_depth_of_nesting_is_refused_without_a_row(db: AsyncSession) -> None:
    """The message is read twice, here and by the library, and what one of them refuses
    the other never takes."""
    _, token = await user_with_token(db, "viewer", ["*:read"])
    seen = {}
    for depth in (*range(190, 270, 4), 990, 20_000, 200_000):
        before = len(await _rows(db))
        response = await _sent(token, _DEEP % (b"[" * depth, b"x", b"]" * depth))
        seen[depth] = (response.status_code < 500, len(await _rows(db)) - before)

    assert {depth: was for depth, was in seen.items() if was != (True, 1)} == {}


async def test_an_audit_that_fails_changes_no_answer(
    db: AsyncSession, lines: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: object, **__: object) -> None:
        raise RuntimeError("no database")

    _, token = await user_with_token(db, "viewer", ["*:read"])
    monkeypatch.setattr(MCPToolCallCRUD, "log_call", fails)

    response = await _sent(token, _message(id=1, method=SECRET))

    assert response.json()["error"]["code"] == -32601
    assert any("Failed to log MCP tool call" in line for line in lines)
    assert [line for line in lines if SECRET in line] == []


async def test_a_body_past_the_limit_leaves_a_row(
    db: AsyncSession, lines: list[str]
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    response = await _sent(token, SECRET.encode() + b"x" * MCP_MAX_BODY)

    assert response.status_code == 413
    [row] = await _rows(db)
    assert (row.tool_name, row.success) == ("message:unread", False)
    assert row.error_message == f"Not read: The body is over {MCP_MAX_BODY} bytes"
    assert row.api_token_id is not None
    assert [line for line in lines if SECRET in line] == []


@pytest.mark.parametrize("method", ["ping", "tools/list", "initialize"])
async def test_what_the_protocol_asks_of_every_server_is_answered(
    db: AsyncSession, method: str
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])
    begins = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "a", "version": "1"},
    }

    response = await _sent(
        token,
        _message(id=1, method=method, params=begins if method == "initialize" else {}),
    )

    assert response.status_code == 200
    assert "result" in response.json()
    assert await _rows(db) == []


async def test_a_lone_surrogate_is_an_argument_like_any_other(
    db: AsyncSession, lines: list[str]
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    response = await _sent(
        token, _call("list_checks", {"search": f"\ud800{SECRET}"}, id=1)
    )

    assert response.status_code == 200
    [row] = await _rows(db)
    assert row.tool_name == "list_checks"
    assert [line for line in lines if SECRET in line] == []


async def test_a_notification_from_a_later_protocol_is_taken_and_kept(
    db: AsyncSession, lines: list[str]
) -> None:
    """A client that tells of something new is not turned away for it."""
    _, token = await user_with_token(db, "viewer", ["*:read"])

    response = await _sent(
        token, _message(method=f"notifications/{SECRET}", params=_GOOD)
    )

    assert response.status_code == 202
    [row] = await _rows(db)
    assert (row.tool_name, row.success) == ("message:unknown", False)
    assert [line for line in lines if SECRET in line] == []


async def test_a_notification_the_protocol_has_is_taken_as_before(
    db: AsyncSession, lines: list[str]
) -> None:
    """One cancelled that is not known asks for nothing and is refused nothing."""
    _, token = await user_with_token(db, "viewer", ["*:read"])

    for body in (
        _message(method="notifications/initialized"),
        _message(
            method="notifications/cancelled",
            params={"requestId": SECRET, "reason": SECRET},
        ),
    ):
        response = await _sent(token, body)
        assert response.status_code == 202

    assert await _rows(db) == []
    assert [line for line in lines if SECRET in line] == []


async def test_an_unknown_tool_s_name_is_in_no_line(
    db: AsyncSession, lines: list[str]
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    response = await _sent(token, _call(SECRET, _GOOD, id=1))

    assert f"Unknown tool: {SECRET}" in response.text
    [row] = await _rows(db)
    assert (row.tool_name, row.denial_code) == (SECRET, "unknown_tool")
    assert any("MCP authorization denied" in line for line in lines)
    assert [line for line in lines if SECRET in line] == []


@pytest.mark.parametrize("method", ["tools/call", "prompts/get"])
@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("lsw_" + "Ab3" * 15, "<a name of 49 characters>"),
        ("a name with spaces", "<a name of 18 characters>"),
        ("n" * 250, "n" * 100 + "... <250 characters>"),
    ],
    ids=["a token", "no name", "long"],
)
async def test_an_unknown_name_is_answered_cut_and_masked(
    db: AsyncSession, method: str, name: str, shown: str
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    response = await _sent(token, _message(id=1, method=method, params={"name": name}))

    assert shown in response.text
    assert name not in response.text
    [row] = await _rows(db)
    assert name not in f"{row.tool_name} {row.error_message}"


async def test_refused_messages_spend_the_token_s_budget(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One row a request, so they fill the audit no faster than calls do."""
    _, token = await user_with_token(db, "viewer", ["*:read"])
    monkeypatch.setattr(rate_limit.mcp_token_calls, "retry_after", _allowing(3))
    headers = {"Authorization": f"Bearer {token}"}
    async with mcp_http() as http:
        answers = [
            (await http.post("/mcp/", headers=headers, content=b"{")).status_code
            for _ in range(5)
        ]

    assert answers == [400, 400, 400, 429, 429]
    assert len(await _rows(db)) == 3


def _allowing(calls: int) -> Any:
    left = iter([None] * calls)
    return lambda *_: next(left, 7)


async def test_a_good_call_s_lines_are_as_they_were(
    db: AsyncSession, lines: list[str]
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    response = await _sent(token, _call("whoami", {}, id=1))

    assert response.status_code == 200
    for said in (
        "StreamableHTTP session manager started",
        "Processing request of type CallToolRequest",
        "Terminating session: None",
        "StreamableHTTP session manager shutting down",
    ):
        assert any(line.startswith(said) for line in lines), said
