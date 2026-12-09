"""An agent's tags hold no comma, by any path that sets them.

The web edit form sends an agent's tags back as one comma-joined field, so a tag
holding a comma came back from any save split in two. An agent's tags decide which
replicate and distribute checks it runs, synthetic ones included: a registrant's
`["env,prod"]` became `["env", "prod"]` on an admin's interval-only save, and the
agent was handed a synthetic check selecting `prod` that no one placed there.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.schemas.admin_agent_schema import AdminAgentUpdate
from app.schemas.base_schema import storable_tags
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
    ) as c:
        yield c


async def _register(db: AsyncSession, client: AsyncClient, tags: list[str]) -> int:
    _, token = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="comma-tags"), created_by="tests"
    )
    resp = await client.post(
        "/api/v1/agent/register",
        json={"hostname": "edge-comma", "tags": tags},
        headers={"Authorization": f"Bearer {token}"},
    )
    return resp.status_code


async def test_registration_refuses_a_comma_tag(db, client) -> None:
    assert await _register(db, client, ["env,prod"]) == 422


async def test_registration_takes_tags_without_a_comma(db, client) -> None:
    assert await _register(db, client, ["env", "prod"]) == 201


def test_the_admin_api_refuses_a_comma_tag() -> None:
    with pytest.raises(ValidationError):
        AdminAgentUpdate.model_validate({"tags": ["env,prod"]})
    assert AdminAgentUpdate.model_validate({"tags": ["env", "prod"]}).tags == [
        "env",
        "prod",
    ]


def test_a_pending_heartbeats_comma_tag_is_not_stored() -> None:
    # The heartbeat stores a pending agent's declared tags only when they fit.
    assert storable_tags(["env,prod"]) is None
    assert storable_tags(["env", "prod"]) == ["env", "prod"]
