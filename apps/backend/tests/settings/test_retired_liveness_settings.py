"""The retired settings stay stored, unused and unshown.

`metrics.agent_timeout_seconds` and `general.agent_stale_threshold_seconds`
set the `luxswirl_agent_up` metric and the agents page's stale highlight apart
from the one liveness rule; the `system.*` and `job.*` ones governed nothing.
They are gone from the defaults; a row an existing
install stored stays in the table, and no reader uses it, lists it, serves it
or lets anyone set it, and nothing errors on it.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.default_settings import DEFAULT_SETTINGS
from app.core.rate_limit import limiter
from app.crud.setting_crud import SettingCRUD
from app.main import app
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

RETIRED = {
    "metrics.agent_timeout_seconds": ("metrics", "Agent Timeout (seconds)"),
    "general.agent_stale_threshold_seconds": (
        "general",
        "Agent Stale Threshold (seconds)",
    ),
    "system.metrics_ttl_seconds": ("system", "Metrics TTL (seconds)"),
    "system.max_history_points": ("system", "Max History Points"),
    "system.agent_active_window_minutes": (
        "system",
        "Agent Active Window (minutes)",
    ),
    "job.default_timeout_seconds": ("job", "Default Job Timeout (seconds)"),
    "job.synthetic_timeout_seconds": ("job", "Synthetic Job Timeout (seconds)"),
}
SETTINGS = "/api/v1/admin/settings"


async def _stored_by_an_old_install(db: AsyncSession) -> None:
    """The rows an install from before the retirement stored, at their
    widest: an hour, so a reader of either would read an agent as up."""
    await SettingsCoreService.ensure_default_settings(db)
    for key, (category, display_name) in RETIRED.items():
        row = await SettingCRUD.get_by_key(db, key)
        if row is None:
            await SettingsCoreService.create_setting(
                db=db,
                key=key,
                category=category,
                value=3600,
                display_name=display_name,
            )
        else:
            row.value = {"value": 3600, "type": "int"}
            await SettingCRUD.save_setting(db, row)


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    await _stored_by_an_old_install(db)
    await SettingsCoreService.update_setting(db, "metrics.auth_required", False)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _admin_token(db: AsyncSession) -> dict[str, str]:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="admin", scopes=["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def _admin_session(db: AsyncSession, client: AsyncClient) -> None:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    client.cookies.set(settings.security.session_cookie_name, token)


def test_the_retired_settings_are_not_defaults() -> None:
    keys = {entry["key"] for entry in DEFAULT_SETTINGS}

    assert keys.isdisjoint(RETIRED)


async def test_the_stored_rows_stay(db: AsyncSession) -> None:
    await _stored_by_an_old_install(db)

    for key in RETIRED:
        assert await SettingCRUD.get_by_key(db, key) is not None


async def test_the_admin_api_neither_lists_nor_serves_nor_sets_them(
    db: AsyncSession, client: AsyncClient
) -> None:
    admin = await _admin_token(db)

    listed = await client.get(SETTINGS, headers=admin)
    assert listed.status_code == 200, listed.text
    keys = {row["key"] for row in api_body(listed)}
    assert keys.isdisjoint(RETIRED)
    assert "check.default_interval" in keys
    for key in RETIRED:
        one = await client.get(f"{SETTINGS}/{key}", headers=admin)
        put = await client.put(f"{SETTINGS}/{key}", json={"value": 60}, headers=admin)
        reset = await client.post(f"{SETTINGS}/{key}/reset", headers=admin)
        assert one.status_code == 404, one.text
        assert put.status_code == 404, put.text
        assert reset.status_code == 404, reset.text


async def test_the_web_pages_render_without_them(
    db: AsyncSession, client: AsyncClient
) -> None:
    await _admin_session(db, client)

    defaults = await client.get("/settings/defaults")
    keys_page = await client.get("/settings/registration-keys")
    agents = await client.get("/agents")
    for key in RETIRED:
        update = await client.post(f"/settings/{key}/update", data={"value": "60"})
        assert update.status_code == 404, update.text

    assert defaults.status_code == 200, defaults.text
    assert keys_page.status_code == 200, keys_page.text
    assert agents.status_code == 200, agents.text
    for _category, display_name in RETIRED.values():
        assert display_name not in defaults.text
    assert "Agent Timeout Threshold" not in keys_page.text


async def test_a_stored_timeout_does_not_hold_an_agent_up(
    db: AsyncSession, client: AsyncClient
) -> None:
    """The stored hour would hold an agent silent for ten minutes up; the
    liveness rule reads it down."""
    db.add(
        make_agent(
            agent_name="retired-timeout",
            heartbeat_interval=60,
            last_seen=utc_now() - timedelta(minutes=10),
        )
    )
    await db.flush()

    resp = await client.get("/metrics")

    assert resp.status_code == 200, resp.text
    found = re.search(
        r'^luxswirl_agent_up\{agent="retired-timeout"\} (\S+)$', resp.text, re.M
    )
    assert found, resp.text[:2000]
    assert float(found.group(1)) == 0.0
