"""How the web pages send a refused request elsewhere (sign in, the first-run
setup, the required password change, home).

A 307 has the browser send the same request again, so a form posted after its
session ended went, passwords included, to /login. A write is answered 303, which
a browser follows with a GET and no body. htmx follows any 3xx inside its own
request and would swap the page it lands on into a fragment, so it gets
`HX-Redirect` instead, which moves the whole page.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BASE = f"https://{settings.allowed_hosts[0]}"
HX = {"HX-Request": "true"}
PASSWORDS = {
    "current_password": "TestPass123!",
    "new_password": "Fresh-Harbor-93!",
    "confirm_password": "Fresh-Harbor-93!",
}

# Who asks, the page they ask for, the form they send, and where each is sent.
REFUSALS = {
    "signed-out": (None, "/profile", "/profile/change-password", "/login"),
    "must-change": (
        {"must_change_password": True},
        "/profile",
        "/profile/update",
        "/change-password?required=true",
    ),
    "not-admin": (
        {"role": "editor"},
        "/settings",
        "/settings/users/create",
        "/?error=admin_required",
    ),
    "not-editor": (
        {"role": "viewer"},
        "/checks/create-form",
        "/checks/create",
        "/?error=editor_required",
    ),
}


@pytest_asyncio.fixture
async def web(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=BASE, headers={"Origin": BASE}
    ) as client:
        yield client


async def _browse_as(
    db: AsyncSession, web: AsyncClient, user_fields: dict[str, object] | None
) -> None:
    user = make_user(**(user_fields or {}))
    db.add(user)
    await db.flush()
    if user_fields is not None:
        _, token = await AuthCoreService().create_session(db, user.id)
        web.cookies.set(settings.security.session_cookie_name, token)


@pytest.mark.parametrize("who", REFUSALS)
async def test_a_refused_form_is_never_sent_on(
    db: AsyncSession, web: AsyncClient, who: str
) -> None:
    fields, page, form, target = REFUSALS[who]
    await _browse_as(db, web, fields)

    seen = await web.get(page)
    sent = await web.post(form, data=PASSWORDS)

    # A page may be asked for again; a form may not.
    assert seen.status_code == 307
    assert seen.headers["location"].startswith(target)
    assert (sent.status_code, sent.headers["location"]) == (303, target)


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("who", REFUSALS)
async def test_htmx_moves_the_whole_page(
    db: AsyncSession, web: AsyncClient, who: str, method: str
) -> None:
    fields, page, form, target = REFUSALS[who]
    await _browse_as(db, web, fields)

    answer = await web.request(method, page if method == "GET" else form, headers=HX)

    assert answer.status_code == 204
    assert answer.headers["hx-redirect"] == target
    assert "location" not in answer.headers


async def test_first_run_sends_a_form_to_the_setup_page(web: AsyncClient) -> None:
    sent = await web.post("/profile/update", data={"full_name": "Ada"})
    fragment = await web.post("/profile/update", headers=HX)

    assert (sent.status_code, sent.headers["location"]) == (303, "/setup")
    assert (fragment.status_code, fragment.headers["hx-redirect"]) == (204, "/setup")


@pytest.mark.parametrize(
    ("current", "back"),
    [
        (f"{BASE}/checks?page=2", "%2Fchecks%3Fpage%3D2"),
        # Only the path is taken: another site's address names a page here.
        ("https://evil.example/checks", "%2Fchecks"),
        ("https://evil.example//evil.example/x", None),
        ("http://[broken", None),
        ("", None),
    ],
)
async def test_sign_in_returns_to_the_page_htmx_was_on(
    db: AsyncSession, web: AsyncClient, current: str, back: str | None
) -> None:
    """Never to the fragment's own path, which is no page to land on."""
    await _browse_as(db, web, None)

    answer = await web.post(
        "/profile/update", headers={**HX, "HX-Current-URL": current}
    )

    expected = f"/login?redirect={back}" if back else "/login"
    assert answer.headers["hx-redirect"] == expected


async def test_htmx_restoring_a_page_from_history_follows_the_redirect(
    db: AsyncSession, web: AsyncClient
) -> None:
    """That request reads no HX-Redirect: it swaps in the page it is answered."""
    await _browse_as(db, web, None)

    answer = await web.get(
        "/dashboard", headers={**HX, "HX-History-Restore-Request": "true"}
    )

    assert answer.status_code == 307
    assert answer.headers["location"] == "/login?redirect=%2Fdashboard"
