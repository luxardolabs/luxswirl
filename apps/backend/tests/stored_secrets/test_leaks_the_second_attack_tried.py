"""A login pasted where an address belongs is kept nowhere, and a dirty row costs an
agent nothing over HTTP."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.agent_key import new_agent_key
from app.core.bcrypt_secret import bcrypt_hash_threaded
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.mcp.tools.stored_secrets import TOOLS
from app.models.stored_secret_model import StoredSecret
from app.services.core.mcp_audit_core_service import audited_arguments
from app.shared.database_login import DatabaseLogin
from fixtures.envelope import api_body
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    DATABASE,
    SECRETS,
    caller,
    holder,
    make_login,
    make_secret,
)

pytestmark = pytest.mark.integration

PASTED = [
    "hunter2-long",
    "hunter2/long",
    "hunter2@long",
    "hunter2#long",
    "hun ter2long",
]


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


@pytest.mark.parametrize("password", PASTED)
async def test_a_login_pasted_as_an_address_is_kept_nowhere(
    db: AsyncSession, password: str, caplog: pytest.LogCaptureFixture
) -> None:
    schema = {t.name: t.inputSchema for t in TOOLS}["create_secret"]
    pasted = f"postgresql://monitor:{password}@db.example.test/app"
    row = str(audited_arguments({"name": "db", "origins": [pasted]}, schema))
    pieces = [password, *(p for p in ("hunter2", "ter2long") if p in password)]
    assert not [p for p in pieces if p in row], row
    admin, agent = await caller(db), await holder(db)
    answer = await make_secret(admin, agent, origins=[pasted])
    assert answer.status_code == 422
    assert password not in answer.text and password not in caplog.text


@pytest.mark.parametrize("junk", [False, True], ids=["control", "junk"])
async def test_the_agent_still_gets_its_checks(db: AsyncSession, junk: bool) -> None:
    admin, agent = await caller(db), await holder(db)
    key = new_agent_key()
    agent.api_key_hash = await bcrypt_hash_threaded(key)
    secret = api_body(await make_secret(admin, agent))
    await make_login(admin, agent)
    row = await db.get(StoredSecret, UUID(secret["id"]))
    assert row is not None
    if junk:
        row.origins = [DATABASE, "junk"]
    await db.flush()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Authorization": f"Bearer {key}"},
    ) as http:
        answer = await http.get(
            "/api/v1/agent/checks",
            params={"agent_id": str(agent.id), "features": ["secrets"]},
        )
    assert answer.status_code == 200, (answer.status_code, answer.text[:300])
    assert (await admin.get(SECRETS)).status_code == 200


@pytest.mark.parametrize(
    ("text", "host", "port"),
    [
        ("postgresql://u:{{secret:a}}@db.test/x", "db.test", 5432),
        ("mysql://u:{{secret:a}}@[::1]:3307/x", "::1", 3307),
        ("postgresql://u%40x:{{ secret:a }}@DB.Test.:6000", "db.test", 6000),
        ("postgresql://u:{{secret:a}}@my_db/x", "my_db", 5432),
    ],
)
def test_the_forms_people_write(text: str, host: str, port: int) -> None:
    read = DatabaseLogin.parse(text)
    assert (read.origin.host, read.origin.port) == (host, port)
