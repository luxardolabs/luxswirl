"""A request writes nothing once what let it in has ended, whatever it does and wherever
it waits.

A request is signed in before its work, and can then wait on a row somebody else holds.
A stolen admin session that waited behind the owner's password change went on to reset
the password to the thief's: the reset ends the user's own sessions itself, and with them
went the one write that would have failed.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from uuid import uuid4

import pytest
from app.core.config import settings
from app.core.display_settings import current_display_settings, update_display_settings
from app.core.rate_limit import limiter
from app.crud.session_crud import SessionCRUD
from app.main import app
from app.models.status_page_model import StatusPage
from app.models.user_model import User
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.ended_sign_in import (
    end_after_sign_in,
    signed_in_client,
    stored_state,
    waits_for_a_lock,
)
from fixtures.factories import make_agent, make_user
from sqlalchemy import func, select

pytestmark = pytest.mark.integration

RIGHT = "TestPass123!"
NEW = "Br4nd-New!Pass-xyz"
THIEFS = "Th1ef-Chosen!Pass-1"


@pytest.fixture(autouse=True)
def signed_in_only(monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    # As the defaults have it, whatever an earlier test left in memory.
    before = current_display_settings()
    update_display_settings(time_format="24h")
    limiter.reset()
    yield
    limiter.reset()
    update_display_settings(time_format=before.time_format)


# What each writes with a form it takes: ME is the signed-in admin.
FORMS: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "settings.update": ({"key": "general.time_format"}, {"value": "12h"}),
    "users.create": (
        {},
        {"username": "newone", "password": NEW, "role": "admin", "is_active": "true"},
    ),
    "users.update": ({"user_id": "OTHER"}, {"role": "admin", "is_active": "true"}),
    "users.reset_password": ({"user_id": "ME"}, {"new_password": NEW}),
    "users.delete": ({"user_id": "OTHER"}, {}),
    "status_pages.update": (
        {"status_page_id": "PAGE"},
        {"name": "P2", "slug": "p2", "is_public": "true"},
    ),
    "secrets.create": (
        {},
        {
            "name": "sec",
            "secret_value": "v4lue-long",
            "origins": "https://93.184.216.34",
            "agent_ids": "AGENT",
        },
    ),
    "scripts.create": (
        {},
        {
            "name": "scr",
            "script_code": "async def run_check(page):\n    return True\n",
        },
    ),
    "profile.change_password": (
        {},
        {"current_password": RIGHT, "new_password": NEW, "confirm_password": NEW},
    ),
    "auth.change_password": (
        {},
        {"current_password": RIGHT, "new_password": NEW, "confirm_password": NEW},
    ),
    "profile.update": ({}, {"full_name": "Somebody Else"}),
    "api_tokens.create": ({}, {"name": "tok", "access": "full"}),
    "registration_keys.create": ({}, {"name": "rk"}),
}


@pytest.mark.parametrize("ends", [False, True], ids=["live", "ended"])
@pytest.mark.parametrize("route", FORMS)
async def test_a_form_it_takes_is_written_only_in_its_session(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, route: str, ends: bool
) -> None:
    async with worker_db() as s:
        await SettingsCoreService.ensure_default_settings(s)
        me, spare = (
            make_user(username=f"adm-{uuid4().hex[:6]}", role="admin") for _ in "12"
        )
        other = make_user(username=f"oth-{uuid4().hex[:6]}", role="viewer")
        # One that can be given a secret: it proved its key is its own.
        agent = make_agent(recovery_secret_hash="0" * 64)
        page = StatusPage(slug="old", name="Old")
        s.add_all([me, spare, other, agent, page])
        await s.flush()
        _, token = await AuthCoreService().create_session(s, me.id)
        await s.commit()
        names = {
            "ME": str(me.id),
            "OTHER": str(other.id),
            "AGENT": str(agent.id),
            "PAGE": str(page.id),
        }
        my_id = me.id

    async def end() -> None:
        async with worker_db() as s:
            await SessionCRUD.delete_active_for_user(s, my_id)
            await s.commit()

    if ends:
        end_after_sign_in(monkeypatch, end)
    path, form = (
        {key: names.get(value, value) for key, value in part.items()}
        for part in FORMS[route]
    )
    async with worker_db() as s:
        before = await stored_state(s)
    async with signed_in_client(token) as client:
        answer = await client.post(app.url_path_for(route, **path), data=form)
    async with worker_db() as s:
        after = await stored_state(s)

    changed = [name for name in after if after[name] != before.get(name)]
    if ends:
        assert (answer.status_code, changed) == (303, [])
    else:
        said = " ".join(re.sub("<[^>]*>", " ", answer.text).split())
        assert answer.status_code < 400, said[-500:]
        assert changed


async def test_a_stolen_session_cannot_undo_the_owners_password_change(
    worker_db: Any,
) -> None:
    """Nothing is patched: the theft waits for the account's row, which the owner's
    change holds."""
    async with worker_db() as s:
        me = make_user(username=f"adm-{uuid4().hex[:6]}", role="admin")
        s.add(me)
        await s.flush()
        _, stolen = await AuthCoreService().create_session(s, me.id)
        await s.commit()
        my_id = me.id
    reset = app.url_path_for("users.reset_password", user_id=str(my_id))

    async with signed_in_client(stolen) as client, worker_db() as owner:
        await AuthCoreService().change_password(owner, my_id, RIGHT, NEW)
        theft = asyncio.create_task(
            client.post(reset, data={"new_password": THIEFS, "must_change": "false"})
        )
        await waits_for_a_lock(worker_db)
        await owner.commit()
        answer = await theft

    async with worker_db() as s:
        stored = await s.scalar(select(User.password_hash).where(User.id == my_id))
    assert AuthCoreService.verify_password(NEW, stored)
    assert answer.status_code == 303


async def test_a_demoted_admin_cannot_promote_themselves_back(worker_db: Any) -> None:
    async with worker_db() as s:
        me, spare = (
            make_user(username=f"adm-{uuid4().hex[:6]}", role="admin") for _ in "12"
        )
        s.add_all([me, spare])
        await s.flush()
        _, token = await AuthCoreService().create_session(s, me.id)
        await s.commit()
        my_id = me.id
    update = app.url_path_for("users.update", user_id=str(my_id))

    async with signed_in_client(token) as client, worker_db() as other_admin:
        user = await other_admin.scalar(
            select(User).where(User.id == my_id).with_for_update()
        )
        user.role = "viewer"
        await SessionCRUD.delete_active_for_user(other_admin, my_id)
        await other_admin.flush()
        undo = asyncio.create_task(
            client.post(update, data={"role": "admin", "is_active": "true"})
        )
        await waits_for_a_lock(worker_db)
        await other_admin.commit()
        answer = await undo

    async with worker_db() as s:
        admins = await s.scalar(
            select(func.count()).select_from(User).where(User.role == "admin")
        )
    assert (answer.status_code, admins) == (303, 1)
