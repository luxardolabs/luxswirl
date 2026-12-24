"""The job form takes from a link only values its fields can hold, and the scan
settings it starts from allow only what a scan accepts."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.default_settings import DEFAULT_SETTINGS
from app.core.rate_limit import limiter
from app.main import app
from app.models.setting_model import Setting
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.jobs.network_scan import NetworkScanParams
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

SCAN_SETTINGS = {
    "timeout": "job.network_scan_timeout",
    "max_concurrent": "job.network_scan_max_concurrent",
}


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
        cookies={settings.security.session_cookie_name: token},
    ) as c:
        yield c
    limiter.reset()


async def _form(client: AsyncClient, prefill: str) -> str:
    response = await client.get(
        f"/jobs/create-form?job_type=network_scan&prefill_params={quote(prefill)}"
    )
    assert response.status_code == 200, response.text[:200]
    return response.text


@pytest.mark.integration
@pytest.mark.parametrize(
    "prefill",
    [
        "5",
        "[1]",
        "{nope",
        "[" * 5000,
        '{"ports": 5}',
        '{"ports": ["a"]}',
        '{"timeout": [1]}',
        '{"other": 1}',
    ],
)
async def test_a_prefill_the_form_cannot_hold_is_ignored(
    client: AsyncClient, prefill: str
) -> None:
    assert "22,80,443,3306,5432,8080,8443" in await _form(client, prefill)


@pytest.mark.integration
async def test_a_prefill_the_form_can_hold_is_kept_beside_one_it_cannot(
    client: AsyncClient,
) -> None:
    prefill = {"subnet": "not a network", "ports": [81, 82], "timeout": "x"}
    form = await _form(client, json.dumps(prefill))

    assert 'value="not a network"' in form  # the form says what is wrong with it
    assert 'value="81,82"' in form


@pytest.mark.unit
@pytest.mark.parametrize("field", SCAN_SETTINGS)
def test_a_scan_setting_allows_what_a_scan_accepts(field: str) -> None:
    schema: dict[str, Any] = NetworkScanParams.model_json_schema()["properties"][field]
    setting = next(s for s in DEFAULT_SETTINGS if s["key"] == SCAN_SETTINGS[field])

    assert setting["validation"] == {
        "min": schema["minimum"],
        "max": schema["maximum"],
    }


@pytest.mark.integration
async def test_a_stored_setting_past_what_a_scan_accepts_is_offered_within_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    for field, value in (("timeout", 45), ("max_concurrent", 1)):
        row = await db.scalar(
            select(Setting).where(Setting.key == SCAN_SETTINGS[field])
        )
        assert row is not None
        row.set_typed_value(value)
    await db.flush()

    form = await _form(client, "{}")

    for name, value in (("timeout", 30), ("max_concurrent", 10)):
        field_tag = form.split(f'name="{name}"', 1)
        tag = field_tag[0].rsplit("<input", 1)[1] + field_tag[1].split(">", 1)[0]
        assert f'value="{value}"' in tag
