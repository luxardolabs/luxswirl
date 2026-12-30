"""The user forms (/settings/users) store what the admin sees: a box left
unticked means no, a request that leaves a box out altogether makes no weaker
account, a lock reads as one only while it runs, a disabled account always
reads Inactive, and the edit panel resets a password.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from datetime import timedelta
from html.parser import HTMLParser
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.user_model import User
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.password_core_service import PasswordCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PASSWORD = "Fresh-Harbor-Lantern-93!"
LISTS = ["/settings/users", "/settings/users/partials/table"]


@pytest_asyncio.fixture
async def client(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    await SettingsCoreService.ensure_default_settings(db)
    limiter.reset()
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    host = settings.allowed_hosts[0]
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{host}",
        headers={"Origin": f"https://{host}"},
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c
    limiter.reset()


async def _add(db: AsyncSession, **fields: object) -> User:
    user = make_user(**fields)
    db.add(user)
    await db.flush()
    return user


class _Forms(HTMLParser):
    """Each form of a page by its hx-post, with its inputs in page order."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: dict[str, list[dict[str, str | None]]] = {}
        self._inputs: list[dict[str, str | None]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        read = dict(attrs)
        if tag == "form":
            self._inputs = self.forms.setdefault(read.get("hx-post") or "", [])
        elif tag == "input" and self._inputs is not None and read.get("name"):
            self._inputs.append(read)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._inputs = None


async def _submit(
    client: AsyncClient,
    page: str,
    action: str,
    typed: dict[str, str],
    boxes: dict[str, bool],
) -> Response:
    """Post the form as a browser does: its fields in page order, a hidden one as
    it is, a box only while it is ticked."""
    drawn = _Forms()
    drawn.feed((await client.get(page)).text)
    inputs = drawn.forms[action]
    assert set(boxes) <= {i["name"] for i in inputs if i.get("type") == "checkbox"}
    posted: dict[str, list[str]] = {name: [value] for name, value in typed.items()}
    for field in inputs:
        name = str(field["name"])
        kind = field.get("type")
        if kind == "hidden" or (kind == "checkbox" and boxes.get(name)):
            posted.setdefault(name, []).append(field.get("value") or "")
    return await client.post(action, data=posted)


async def _by_name(db: AsyncSession, username: str) -> User:
    return (
        await db.execute(select(User).where(User.username == username))
    ).scalar_one()


# ── Boxes ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("must_change", [True, False])
async def test_the_create_form_stores_its_boxes_as_drawn(
    client: AsyncClient, db: AsyncSession, active: bool, must_change: bool
) -> None:
    resp = await _submit(
        client,
        "/settings/users/create-form",
        "/settings/users/create",
        {"username": "drawn", "password": PASSWORD, "role": "editor"},
        {"is_active": active, "must_change_password": must_change},
    )

    # One of the two alone: each loads the page again, and cuts the other's load off.
    assert resp.headers.get("HX-Trigger") == "refreshPage", resp.text
    assert "HX-Refresh" not in resp.headers
    user = await _by_name(db, "drawn")
    assert (user.is_active, user.must_change_password) == (active, must_change)


async def test_a_create_that_names_no_box_makes_no_weaker_account(
    client: AsyncClient, db: AsyncSession
) -> None:
    await client.post(
        "/settings/users/create", data={"username": "bare", "password": PASSWORD}
    )

    user = await _by_name(db, "bare")
    assert (user.is_active, user.must_change_password) == (False, True)


@pytest.mark.parametrize("must_change", [True, False])
async def test_the_edit_form_stores_its_boxes_as_drawn(
    client: AsyncClient, db: AsyncSession, must_change: bool
) -> None:
    user = await _add(db, role="editor", must_change_password=not must_change)

    resp = await _submit(
        client,
        f"/settings/users/{user.id}/edit-form",
        f"/settings/users/{user.id}/update",
        {"role": "editor"},
        {"is_active": False, "must_change_password": must_change},
    )

    assert resp.status_code == 200, resp.text
    await db.refresh(user)
    assert (user.is_active, user.must_change_password) == (False, must_change)


async def test_an_update_that_leaves_the_forced_change_out_keeps_it(
    client: AsyncClient, db: AsyncSession
) -> None:
    user = await _add(db, role="viewer", must_change_password=True)

    resp = await client.post(
        f"/settings/users/{user.id}/update",
        data={"role": "viewer", "is_active": "true"},
    )

    assert resp.status_code == 200, resp.text
    await db.refresh(user)
    assert user.must_change_password is True


# ── What the pages say of an account ────────────────────────────────────────


async def _status(client: AsyncClient, path: str, user_id: UUID) -> str:
    row = re.search(
        rf'<tr id="user-{user_id}">.*?</tr>', (await client.get(path)).text, re.S
    )
    assert row, "the user is not listed"
    return row.group(0)


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize(
    ("active", "lock_minutes", "shown"),
    [
        (True, 5, {"Locked"}),
        (True, -5, {"Active"}),
        (True, None, {"Active"}),
        (False, 5, {"Locked", "Inactive"}),
        (False, -5, {"Inactive"}),
    ],
)
async def test_the_list_shows_a_running_lock_and_a_disabled_account(
    client: AsyncClient,
    db: AsyncSession,
    path: str,
    active: bool,
    lock_minutes: int | None,
    shown: set[str],
) -> None:
    locked_until = (
        None if lock_minutes is None else utc_now() + timedelta(minutes=lock_minutes)
    )
    user = await _add(db, is_active=active, locked_until=locked_until)

    row = await _status(client, path, user.id)

    assert set(re.findall(r"\b(Locked|Inactive|Active)\b", row)) == shown
    assert (f"/settings/users/{user.id}/unlock" in row) is ("Locked" in shown)


@pytest.mark.parametrize(("minutes", "offered"), [(5, True), (-5, False)])
async def test_the_edit_panel_offers_an_unlock_only_while_the_lock_runs(
    client: AsyncClient, db: AsyncSession, minutes: int, offered: bool
) -> None:
    user = await _add(db, locked_until=utc_now() + timedelta(minutes=minutes))

    panel = (await client.get(f"/settings/users/{user.id}/edit-form")).text

    assert ("Account Locked" in panel) is offered
    assert (f"/settings/users/{user.id}/unlock" in panel) is offered


# ── Resetting a password ────────────────────────────────────────────────────


@pytest.mark.parametrize("must_change", [True, False])
async def test_the_edit_panel_resets_a_password_and_ends_every_credential(
    client: AsyncClient, db: AsyncSession, must_change: bool
) -> None:
    user = await _add(db, role="editor")
    _, session = await AuthCoreService().create_session(db, user.id)
    _, token = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="laptop", scopes=["*"])
    )

    resp = await _submit(
        client,
        f"/settings/users/{user.id}/edit-form",
        f"/settings/users/{user.id}/reset-password",
        {"new_password": PASSWORD},
        {"must_change": must_change},
    )

    assert resp.status_code == 200, resp.text
    events = json.loads(resp.headers["HX-Trigger"])
    assert {"closeSidePanel", "refreshPage", "showToast"} <= set(events)
    await db.refresh(user)
    assert user.must_change_password is must_change
    assert PasswordCoreService.verify_password(PASSWORD, user.password_hash)
    assert await AuthCoreService().verify_session(db, session) is None
    assert await ApiTokenCoreService.authenticate(db, token) is None


async def test_the_reset_form_says_what_it_ends_and_the_password_rules(
    client: AsyncClient, db: AsyncSession
) -> None:
    user = await _add(db)

    panel = (await client.get(f"/settings/users/{user.id}/edit-form")).text

    assert "Ends the user's sessions and API tokens" in panel.replace("&#39;", "'")
    for rule in (await SettingsCoreService.get_password_policy(db)).requirements:
        assert rule in panel


async def test_a_reset_that_names_no_box_still_forces_a_change(
    client: AsyncClient, db: AsyncSession
) -> None:
    user = await _add(db, must_change_password=False)

    resp = await client.post(
        f"/settings/users/{user.id}/reset-password", data={"new_password": PASSWORD}
    )

    assert resp.status_code < 400, resp.text
    await db.refresh(user)
    assert user.must_change_password is True


@pytest.mark.parametrize(
    ("password", "said"), [("Ab1", "at least"), ("Zq7!" + "x" * 97, "new_password")]
)
async def test_a_refused_reset_shows_the_rule_in_the_panel(
    client: AsyncClient, db: AsyncSession, password: str, said: str
) -> None:
    user = await _add(db)
    before = user.password_hash

    resp = await client.post(
        f"/settings/users/{user.id}/reset-password", data={"new_password": password}
    )

    assert resp.status_code == 400
    assert said in resp.text
    assert password not in resp.text
    await db.refresh(user)
    assert user.password_hash == before
