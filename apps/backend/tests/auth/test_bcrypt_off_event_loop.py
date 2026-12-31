"""Every bcrypt hash and check runs on a worker thread, never on the event loop.

The server is one process: a bcrypt-12 check (about 0.2 s) on the event loop
stalls every other request (agent reports, heartbeats, the UI, /health) for as
long, and an anonymous sign-in with an unknown username costs one. Each test
records the thread of every `bcrypt.checkpw` and `bcrypt.hashpw` call while a
password or key path runs, and fails on any made on the event loop's thread.
Judged by thread, not by elapsed time, the verdict does not move with the
machine's load.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import bcrypt
import pytest
import pytest_asyncio
from app.core.agent_key import new_agent_key
from app.core.config import settings
from app.core.rate_limit import limiter
from app.core.security import verify_agent_token
from app.main import app
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.schemas.user_schema import UserCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.registration_key_core_service import (
    RegistrationKeyCoreService,
)
from app.services.core.user_core_service import UserCoreService
from fastapi import HTTPException
from fixtures.acting_admin import an_admin
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

RIGHT = "TestPass123!"


class BcryptCalls:
    """The thread of every bcrypt check and hash made while the test runs."""

    def __init__(self) -> None:
        self.threads: list[int] = []

    def on_loop(self, loop_thread: int) -> int:
        return sum(1 for t in self.threads if t == loop_thread)


@pytest.fixture
def bcrypt_calls(monkeypatch: pytest.MonkeyPatch) -> BcryptCalls:
    calls = BcryptCalls()

    def recorded(real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            calls.threads.append(threading.get_ident())
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(bcrypt, "checkpw", recorded(bcrypt.checkpw))
    monkeypatch.setattr(bcrypt, "hashpw", recorded(bcrypt.hashpw))
    return calls


async def _off_loop[T](calls: BcryptCalls, work: Awaitable[T]) -> T:
    """Await `work`; refuse it unless it made a bcrypt call, and none on the loop."""
    loop_thread = threading.get_ident()
    calls.threads.clear()
    result = await work
    assert calls.threads, "no bcrypt call was made, so nothing was judged"
    assert calls.on_loop(loop_thread) == 0, (
        f"{calls.on_loop(loop_thread)} of {len(calls.threads)} bcrypt calls "
        "ran on the event loop"
    )
    return result


@pytest_asyncio.fixture
async def client(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url=f"https://{settings.allowed_hosts[0]}",
        ) as c:
            yield c
    finally:
        limiter.reset()


async def test_control_a_bcrypt_call_on_the_loop_is_seen(
    bcrypt_calls: BcryptCalls,
) -> None:
    loop_thread = threading.get_ident()
    AuthCoreService.verify_password("x", AuthCoreService._FAKE_PASSWORD_HASH)
    assert bcrypt_calls.on_loop(loop_thread) == 1


async def test_control_a_bcrypt_call_on_a_worker_thread_is_not_on_the_loop(
    bcrypt_calls: BcryptCalls,
) -> None:
    await _off_loop(
        bcrypt_calls,
        asyncio.to_thread(
            AuthCoreService.verify_password, "x", AuthCoreService._FAKE_PASSWORD_HASH
        ),
    )


async def test_an_anonymous_sign_in_runs_bcrypt_off_the_event_loop(
    client: AsyncClient, bcrypt_calls: BcryptCalls
) -> None:
    resp = await _off_loop(
        bcrypt_calls,
        client.post("/login", data={"username": "nobody-here", "password": "x"}),
    )
    assert resp.status_code == 401


async def test_a_sign_in_with_a_wrong_password_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    user = make_user()
    db.add(user)
    await db.flush()
    signed_in = await _off_loop(
        bcrypt_calls,
        AuthCoreService().authenticate_user(
            db, user.username, "wrong", client="", device=None
        ),
    )
    assert signed_in is None


async def test_a_password_change_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    user = make_user()
    db.add(user)
    await db.flush()
    changed = await _off_loop(
        bcrypt_calls,
        AuthCoreService().change_password(db, user.id, RIGHT, "Br4nd-New!Pass-xyz"),
    )
    assert changed is True


async def test_a_password_reset_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    user = make_user()
    db.add(user)
    await db.flush()
    await _off_loop(
        bcrypt_calls,
        AuthCoreService().reset_password(
            db, user.id, "Br4nd-New!Pass-xyz", actor_id=await an_admin(db)
        ),
    )


async def test_creating_a_user_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    created = await _off_loop(
        bcrypt_calls,
        UserCoreService().create_user(
            db, UserCreate(username="off-loop", password="Sup3rSecret!pw")
        ),
    )
    assert created.username == "off-loop"


async def test_an_agent_registration_key_check_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    """An anonymous registration checks the key against every active key."""
    for n in range(2):
        await RegistrationKeyCoreService.create_key(
            db, RegistrationKeyCreate(name=f"off-loop-{n}"), created_by="tests"
        )
    found = await _off_loop(
        bcrypt_calls,
        RegistrationKeyCoreService.verify_key_and_update_usage(
            db, RegistrationKeyCoreService.generate_key()
        ),
    )
    assert found is None


async def test_creating_a_registration_key_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    _, plaintext = await _off_loop(
        bcrypt_calls,
        RegistrationKeyCoreService.create_key(
            db, RegistrationKeyCreate(name="off-loop-create"), created_by="tests"
        ),
    )
    assert plaintext


async def _agent_key_check(authorization: str, key_hash: str) -> int:
    """The status an agent request with `authorization` is answered."""
    try:
        await verify_agent_token(make_agent(api_key_hash=key_hash), authorization)
    except HTTPException as exc:
        return exc.status_code
    return 200


@pytest.mark.parametrize("right", [False, True], ids=["wrong-key", "valid-key"])
async def test_an_agent_key_check_runs_bcrypt_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, bcrypt_calls: BcryptCalls, right: bool
) -> None:
    """Every agent request checks its key; anyone who knows an agent id can
    send a wrong one."""
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    key = new_agent_key()
    key_hash = await asyncio.to_thread(
        lambda: bcrypt.hashpw(key.encode(), bcrypt.gensalt()).decode()
    )
    sent = key if right else new_agent_key()
    code = await _off_loop(bcrypt_calls, _agent_key_check(f"Bearer {sent}", key_hash))
    assert code == (200 if right else 401)


async def test_approving_an_agent_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    agent, _ = await AgentCoreService.register_agent(db, hostname="off-loop.test")
    await db.flush()
    _, key = await _off_loop(
        bcrypt_calls, AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    )
    assert key


async def test_issuing_an_agent_key_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    _, key = await _off_loop(
        bcrypt_calls, AgentKeyCoreService.generate_agent_key(db, agent.id)
    )
    assert key


async def test_regenerating_an_agent_key_runs_bcrypt_off_the_event_loop(
    db: AsyncSession, bcrypt_calls: BcryptCalls
) -> None:
    agent, _ = await AgentCoreService.register_agent(db, hostname="off-loop.test")
    await db.flush()
    await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    _, key = await _off_loop(
        bcrypt_calls, AgentKeyCoreService.regenerate_agent_key(db, agent.id)
    )
    assert key
