"""A request to /mcp acts with the rights its token has once its body is in.

The token is authenticated before the body is read, and a client can hold the
body back for as long as it likes: a token revoked, or its user demoted or
disabled, meanwhile is judged again before the call runs.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.models.api_token_model import ApiToken
from app.models.registration_key_model import RegistrationKey
from app.models.user_model import User
from fixtures.mcp_wire import mcp_http, user_with_token
from sqlalchemy import func, select, update

pytestmark = pytest.mark.integration

BODY = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "create_registration_key", "arguments": {"name": "k"}},
    }
).encode()


async def _cut(worker_db: Any, user_id: UUID, how: str) -> None:
    async with worker_db() as s:
        user = update(User).where(User.id == user_id)
        if how == "revoked":
            await s.execute(
                update(ApiToken)
                .where(ApiToken.user_id == user_id)
                .values(revoked_at=utc_now())
            )
        elif how == "demoted":
            await s.execute(user.values(role="viewer"))
        elif how == "disabled":
            await s.execute(user.values(is_active=False))
        await s.commit()


@pytest.mark.parametrize(
    ("how", "status", "made"),
    [
        ("nothing", 200, 1),
        ("revoked", 401, 0),
        ("disabled", 401, 0),
        ("demoted", 200, 0),
    ],
)
async def test_a_held_call_acts_with_the_rights_of_now(
    worker_db: Any, how: str, status: int, made: int
) -> None:
    async with worker_db() as s:
        user, token = await user_with_token(s, "admin", ["*"])
        user_id = user.id
        await s.commit()

    async def held() -> AsyncIterator[bytes]:
        yield BODY[:1]
        # The rest is asked for only once the token has authenticated.
        async with worker_db() as s:
            used = await s.scalar(
                select(ApiToken.last_used_at).where(ApiToken.user_id == user_id)
            )
        assert used is not None
        await _cut(worker_db, user_id, how)
        yield BODY[1:]

    async with mcp_http() as http:
        answer = await http.post(
            "/mcp/",
            content=held(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )

    async with worker_db() as s:
        keys = await s.scalar(select(func.count()).select_from(RegistrationKey))
    assert (answer.status_code, keys) == (status, made), answer.text
    if how == "demoted":
        assert "FORBIDDEN" in answer.text
