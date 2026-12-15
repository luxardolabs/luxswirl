"""Web sign-in hands the sender's address to the fleet sign-in, so its throttle
keeps one schedule per account and address: one caller's guesses never fill the
schedule the owner signs in on from another address.
"""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.integration

RIGHT = "TestPass123!"


@pytest.fixture
def auth_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def test_the_login_route_signs_in_with_the_senders_address(
    worker_db, auth_on, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with worker_db() as s:
        s.add(make_user(username="per-client"))
        await s.commit()

    seen: list[str | None] = []
    real = AdminBootstrapCoreService.sign_in

    async def recording(self, db, login, password, *, client=None, device=None):
        seen.append(client)
        return await real(self, db, login, password, client=client, device=device)

    monkeypatch.setattr(AdminBootstrapCoreService, "sign_in", recording)

    async with AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.7", 4321)),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        r = await c.post(
            app.url_path_for("auth.login"),
            data={"username": "per-client", "password": RIGHT},
        )
    assert r.status_code in (302, 303), r.text
    assert seen == ["203.0.113.7"]
