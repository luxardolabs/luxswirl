"""A user holds at most so many live API tokens, since each has a request budget
of its own. Revoked and expired tokens leave room; a user past the cap already
keeps what they hold."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import ApiTokenLimitException
from app.main import app
from app.models.api_token_model import ApiToken
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import (
    MAX_LIVE_TOKENS,
    ApiTokenCoreService,
)
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


def _token(user_id: UUID, n: int) -> ApiToken:
    return ApiToken(
        user_id=user_id,
        name=f"t{n}",
        token_hash=f"{user_id.hex}{n:032}",
        token_prefix="lsw_00000000",
        scopes=["*:read"],
    )


async def _user_holding(db: AsyncSession, count: int) -> UUID:
    user = make_user(role="viewer")
    db.add(user)
    await db.flush()
    db.add_all(_token(user.id, n) for n in range(count))
    await db.flush()
    return user.id


async def _live(db: AsyncSession, user_id: UUID) -> int:
    return len(await ApiTokenCoreService.list_tokens(db, user_id))


async def test_the_form_refuses_a_token_past_the_cap(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    user_id = await _user_holding(db, 24)
    await _user_holding(db, 25)  # Another user's tokens count for them alone.
    _, session = await AuthCoreService().create_session(db, user_id)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as web:
        web.cookies.set(settings.security.session_cookie_name, session)
        last = await web.post("/profile/api-tokens", data={"name": "last"})
        past = await web.post("/profile/api-tokens", data={"name": "past"})

    assert "it is shown only this once" in last.text
    assert "it is shown only this once" not in past.text
    assert "You have 25 live API tokens and a user can have at most 25" in past.text
    assert await _live(db, user_id) == 25


@pytest.mark.parametrize("ended", ["revoked_at", "expires_at"])
async def test_an_ended_token_leaves_room(db: AsyncSession, ended: str) -> None:
    user_id = await _user_holding(db, MAX_LIVE_TOKENS)
    first = await db.scalar(
        select(ApiToken.id).where(ApiToken.user_id == user_id).limit(1)
    )
    await db.execute(
        update(ApiToken)
        .where(ApiToken.id == first)
        .values({ended: utc_now() - timedelta(minutes=1)})
    )

    token, _ = await ApiTokenCoreService.create_token(
        db, user_id, ApiTokenCreate(name="next")
    )

    assert token.name == "next"


async def test_a_user_past_the_cap_keeps_every_token(db: AsyncSession) -> None:
    user_id = await _user_holding(db, MAX_LIVE_TOKENS + 5)

    with pytest.raises(ApiTokenLimitException):
        await ApiTokenCoreService.create_token(db, user_id, ApiTokenCreate(name="x"))

    assert await _live(db, user_id) == MAX_LIVE_TOKENS + 5


async def test_two_forms_at_once_make_one_last_token(worker_db) -> None:
    async with worker_db() as db:
        user_id = await _user_holding(db, MAX_LIVE_TOKENS - 1)
        await db.commit()

    async def create(name: str) -> bool:
        async with worker_db() as db:
            try:
                await ApiTokenCoreService.create_token(
                    db, user_id, ApiTokenCreate(name=name)
                )
            except ApiTokenLimitException:
                return False
            await asyncio.sleep(0.3)  # Both have judged before either commits.
            await db.commit()
            return True

    made = await asyncio.gather(create("a"), create("b"))

    assert sorted(made) == [False, True]
    async with worker_db() as db:
        assert await _live(db, user_id) == MAX_LIVE_TOKENS
