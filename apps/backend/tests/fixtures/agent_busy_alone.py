"""Four agent routes answer 503 "busy, send it again" in tests that hold what they need,
so the suite's own judge of server errors leaves them out (EXPECT_5XX, tests/conftest.py).
This one judges them: a test in which one of the four gives any other server error fails."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from app.core.agent_refusals import AgentRefusalMarkMiddleware
from app.core.exceptions import AgentBusyException
from starlette.types import Message, Receive, Scope, Send

BUSY_ROUTES = frozenset(
    f"/api/v1/agent/{name}" for name in ("checks", "artifacts", "heartbeat", "reports")
)

_REAL = AgentRefusalMarkMiddleware.__call__


def _is_busy(status: int, body: bytes) -> bool:
    if status != AgentBusyException.status_code:
        return False
    try:
        said = json.loads(body)
    except ValueError:
        return False
    return isinstance(said, dict) and said.get("error") == AgentBusyException.error_code


@contextmanager
def other_server_errors() -> Iterator[list[str]]:
    """Fills with each server error of the four routes that is not the busy answer, one
    that no handler answered included (`AgentRefusalMarkMiddleware` is around them all)."""
    found: list[str] = []

    async def watched(
        self: AgentRefusalMarkMiddleware, scope: Scope, receive: Receive, send: Send
    ) -> None:
        # An application names itself in the scope; a test of the middleware by itself has none.
        is_judged = scope["type"] == "http" and "app" in scope
        if not is_judged or scope["path"] not in BUSY_ROUTES:
            await _REAL(self, scope, receive, send)
            return
        asked = f"{scope['method']} {scope['path']}"
        status, body = 0, b""

        async def keep(message: Message) -> None:
            nonlocal status, body
            status = message.get("status", status)
            body += message.get("body", b"")
            await send(message)

        try:
            await _REAL(self, scope, receive, keep)
        except Exception as error:
            found.append(f"{asked}: {type(error).__name__}, answered by no handler")
            raise
        if status >= 500 and not _is_busy(status, body):
            found.append(f"{asked}: {status} {body[:300].decode(errors='replace')}")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(AgentRefusalMarkMiddleware, "__call__", watched)
        yield found


@pytest.fixture(autouse=True)
def _agent_routes_fail_only_busy() -> Iterator[None]:
    with other_server_errors() as found:
        yield
    assert not found, f"a server error that is not the busy answer: {found}"
