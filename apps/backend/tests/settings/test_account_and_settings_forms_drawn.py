"""What the sign-in, account and settings forms post, and what their buttons ask for.

A password manager knows a field by its name, type and autocomplete, and the server
reads a form by its names: both are held here, whatever draws the page.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from html.parser import HTMLParser

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PASSWORD = "password"  # the input's type, never a credential


class _Tags(HTMLParser):
    """Every tag of a page, by its attributes."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.seen: list[tuple[str, dict[str, str | None]]] = []
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.seen.append((tag, dict(attrs)))

    def field(self, name: str) -> dict[str, str | None]:
        """The last control of this name, past the hidden field of a box."""
        return [a for _, a in self.seen if a.get("name") == name][-1]

    def asking(self, url: str) -> dict[str, str | None]:
        """The one control that asks for `url`."""
        (found,) = [
            a
            for _, a in self.seen
            if url in (a.get("hx-get"), a.get("hx-post"), a.get("data-ajax-url"))
        ]
        return found


@pytest_asyncio.fixture
async def outside() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        yield c


@pytest_asyncio.fixture
async def client(db: AsyncSession, outside: AsyncClient) -> AsyncClient:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    outside.cookies.set(settings.security.session_cookie_name, token)
    return outside


async def _page(client: AsyncClient, path: str) -> _Tags:
    answer = await client.get(path)
    assert answer.status_code == 200, answer.text[:500]
    return _Tags(answer.text)


async def test_a_password_manager_knows_the_sign_in_form(
    db: AsyncSession, outside: AsyncClient
) -> None:
    db.add(make_user(role="admin"))
    await db.flush()
    page = await _page(outside, "/login?redirect=/outages")

    form = next(a for tag, a in page.seen if tag == "form")
    user, secret = page.field("username"), page.field("password")
    assert (form["method"], form["action"]) == ("POST", "/login")
    assert (user["type"], user["autocomplete"]) == ("text", "username")
    assert (secret["type"], secret["autocomplete"]) == (PASSWORD, "current-password")
    assert "required" in user and "required" in secret
    assert "autofocus" in user
    assert page.field("redirect")["type"] == "hidden"


async def test_a_password_manager_knows_the_change_password_form(
    client: AsyncClient,
) -> None:
    page = await _page(client, "/change-password")

    for name, fills in (
        ("current_password", "current-password"),
        ("new_password", "new-password"),
        ("confirm_password", "new-password"),
    ):
        field = page.field(name)
        assert (field["type"], field["autocomplete"]) == (PASSWORD, fills)
        assert "required" in field
    assert page.field("required")["value"] == "false"


async def test_the_account_panel_posts_the_same_fields(client: AsyncClient) -> None:
    page = await _page(client, "/profile")

    for name in ("current_password", "new_password", "confirm_password"):
        assert page.field(name)["type"] == PASSWORD
    assert page.field("name")["maxlength"] == "100"
    for name in ("full_name", "expires_in_days", "access"):
        assert page.field(name)["id"]


async def test_a_reset_is_asked_for_in_two_clicks_and_redraws_its_card(
    client: AsyncClient, db: AsyncSession
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.set_setting(db, "alert.default_notify_on_recovery", False)
    page = await _page(client, "/settings/defaults")

    reset = page.asking("/settings/alert.default_notify_on_recovery/reset")
    assert reset["data-ajax-method"] == "POST"
    assert reset["data-ajax-target"] == "#setting-alert-default_notify_on_recovery"
    assert reset["data-ajax-swap"] == "outerHTML"
    assert "hx-post" not in reset, "one click would send it"


async def test_the_metrics_switches_turn_over_and_send_nothing_of_their_own(
    client: AsyncClient, db: AsyncSession
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    page = await _page(client, "/settings/registration-keys")

    switch = page.field("enabled")
    assert switch["role"] == "switch"
    assert ("checked" in switch) is await SettingsCoreService.get_setting(
        db, "metrics.enabled"
    )
    assert switch["hx-trigger"] == "change"
    assert switch["hx-params"] == "none"
    turned = await client.post(switch["hx-post"] or "")
    assert ("checked" in _Tags(turned.text).field("enabled")) is (
        "checked" not in switch
    )


@pytest.mark.parametrize("path", ["/settings/users", "/settings/users/partials/table"])
async def test_a_users_edit_opens_in_the_panel(
    client: AsyncClient, db: AsyncSession, path: str
) -> None:
    other = make_user(role="viewer", username="drawn_here")
    db.add(other)
    await db.flush()
    page = await _page(client, f"{path}?search=drawn_here")

    edit = [a for _, a in page.seen if a.get("title") == "Edit"]
    assert [a["hx-target"] for a in edit] == ["#panel-container"]
    assert str(other.id) in (edit[0]["hx-get"] or "")
