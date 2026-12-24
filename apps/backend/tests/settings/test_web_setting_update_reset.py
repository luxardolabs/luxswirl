"""Updating and resetting a setting from its card round-trips through DTOs.

The view reads the setting's type from the core's SettingResponse and renders
the card from the SettingResponse update/reset return; nothing in between is
an ORM row.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from html.parser import HTMLParser
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.default_settings import DEFAULT_SETTINGS
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


async def test_update_then_reset_an_int_setting(
    client: AsyncClient, db: AsyncSession
) -> None:
    await SettingsCoreService.create_setting(
        db, key="test.card_int", category="system", value=50, display_name="Card Int"
    )

    updated = await client.post("/settings/test.card_int/update", data={"value": "75"})
    assert updated.status_code == 200, updated.text
    assert await SettingsCoreService.get_setting(db, "test.card_int") == 75

    reset = await client.post("/settings/test.card_int/reset")
    assert reset.status_code == 200, reset.text
    assert await SettingsCoreService.get_setting(db, "test.card_int") == 50


async def test_a_value_of_the_wrong_type_is_refused(
    client: AsyncClient, db: AsyncSession
) -> None:
    await SettingsCoreService.create_setting(
        db, key="test.card_bad", category="system", value=5, display_name="Card Bad"
    )

    resp = await client.post("/settings/test.card_bad/update", data={"value": "five"})

    assert await SettingsCoreService.get_setting(db, "test.card_bad") == 5
    assert resp.status_code in (200, 400, 422)


class _Card(HTMLParser):
    """The fields of one setting's form, in order: (type, value, ticked)."""

    def __init__(self, page: str, key: str) -> None:
        super().__init__()
        self.fields: list[tuple[str, str, bool]] = []
        form = page.split(f'hx-post="/settings/{key}/update"')[1]
        self.feed("<form " + form.split("</form>")[0])

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "input" and dict(attrs).get("name") == "value":
            field = dict(attrs)
            self.fields.append(
                (field.get("type") or "", field.get("value") or "", "checked" in field)
            )

    def clicked(self) -> str:
        """The body a browser posts once the box is clicked: a box left unticked
        posts nothing."""
        return urlencode(
            [
                ("value", value)
                for kind, value, ticked in self.fields
                if kind != "checkbox" or not ticked
            ]
        )


@pytest.mark.parametrize(
    "key",
    [
        e["key"]
        for e in DEFAULT_SETTINGS
        if e["type"] == "bool" and e["category"] != "metrics"
    ],
)
async def test_every_on_off_setting_switches_both_ways_from_its_card(
    client: AsyncClient, db: AsyncSession, key: str
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.set_setting(db, key, True)

    async def click() -> object:
        card = _Card((await client.get("/settings/defaults")).text, key)
        resp = await client.post(
            f"/settings/{key}/update",
            content=card.clicked(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert resp.status_code == 200, resp.text
        return await SettingsCoreService.get_setting(db, key)

    assert await click() is False
    assert await click() is True


async def test_text_that_is_no_flag_leaves_the_protection_on(
    client: AsyncClient, db: AsyncSession
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    key = "security.block_cloud_metadata"

    resp = await client.post(f"/settings/{key}/update", data={"value": "enabled"})

    assert resp.status_code == 400
    assert await SettingsCoreService.get_setting(db, key) is True


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/settings/a%00b/reset"),
        ("POST", "/settings/a%00b/update"),
        ("GET", "/scheduler/jobs/a%00b/history"),
        ("POST", "/scheduler/jobs/a%00b/toggle"),
        ("POST", "/scheduler/jobs/a%00b/run"),
        ("POST", "/scheduler/jobs/a%00b/reset"),
    ],
)
async def test_a_key_no_row_can_hold_is_refused(
    client: AsyncClient, method: str, path: str
) -> None:
    resp = await client.request(
        method, path, data={"value": "1"} if method == "POST" else None
    )

    assert resp.status_code == 422, resp.text
