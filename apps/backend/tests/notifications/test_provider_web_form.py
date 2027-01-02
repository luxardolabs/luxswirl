"""The provider form saves what it shows: each field as its type, a password of
digits as the text it is, an unticked box as false."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.notification_provider_model import NotificationProvider
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_notification_provider, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOOK = "http://127.0.0.1:9/h"


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    editor = make_user(role="editor")
    db.add(editor)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, editor.id)
    host = f"https://{settings.allowed_hosts[0]}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=host, headers={"Origin": host}
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, session)
        yield c
    limiter.reset()


async def _stored(db: AsyncSession) -> NotificationProvider:
    db.expire_all()
    return (await db.scalars(select(NotificationProvider))).one()


def _posted(html: str) -> dict[str, str]:
    """What a browser posts of the form as drawn: every named control, a box only
    when it is ticked, a select's chosen option."""
    form: dict[str, str] = {}
    for tag in re.findall(r"<input[^>]*>", html):
        given = dict(re.findall(r'([a-z_-]+)="([^"]*)"', tag))
        if "name" not in given:
            continue
        if given.get("type") == "checkbox" and not re.search(r"\schecked\b", tag):
            continue
        form[given["name"]] = given.get("value", "")
    for name, options in re.findall(
        r'<select[^>]*?name="([^"]+)".*?>(.*?)</select>', html, re.S
    ):
        chosen = re.search(r'value="([^"]*)" selected', options)
        form[name] = chosen.group(1) if chosen else ""
    for name in re.findall(r'<textarea[^>]*?name="([^"]+)"', html):
        form[name] = ""
    return form


async def test_an_email_provider_is_saved_as_the_form_shows_it(
    db: AsyncSession, web: AsyncClient
) -> None:
    drawn = await web.get(
        "/notification-providers/create-form", params={"provider_type": "email"}
    )
    form: dict[str, Any] = _posted(drawn.text) | {
        "friendly_name": "mail",
        "config_hostname": "smtp.example.test",
        "config_username": "1234",
        "config_password": "00123456",
        "config_from_email": "a@example.test",
        "config_to_email": "b@example.test",
    }

    made = await web.post("/notification-providers/create", data=form)

    assert made.status_code == 200, made.text
    provider = await _stored(db)
    assert provider.config == {
        "hostname": "smtp.example.test",
        "port": 587,
        "security": "starttls",
        "ignore_tls_error": False,
        "username": "1234",
        "password": "00123456",
        "from_email": "a@example.test",
        "to_email": "b@example.test",
        "timeout_seconds": 30,
    }
    assert (provider.is_enabled, provider.is_default_enabled) == (True, False)


async def test_an_edit_unticks_a_box_and_keeps_what_the_form_does_not_show(
    db: AsyncSession, web: AsyncClient
) -> None:
    provider = make_notification_provider(
        config={
            "post_url": HOOK,
            "timeout": 5,
            "verify_ssl": True,
            "additional_headers": {"X-A": "b"},
            "custom_message": "kept",
        }
    )
    db.add(provider)
    await db.flush()
    drawn = await web.get(f"/notification-providers/{provider.id}/edit-form")
    form = _posted(drawn.text)
    assert form.pop("config_verify_ssl") == "true"
    form["config_additional_headers"] = '{"X-A": "c"}'

    saved = await web.post(f"/notification-providers/{provider.id}/update", data=form)

    assert saved.status_code == 200, saved.text
    assert (await _stored(db)).config == {
        "post_url": HOOK,
        "request_body_preset": "json",
        "timeout": 5,
        "verify_ssl": False,
        "additional_headers": {"X-A": "c"},
        "custom_message": "kept",
    }


async def test_a_stored_setting_no_send_can_use_never_stops_an_edit(
    db: AsyncSession, web: AsyncClient
) -> None:
    """The form does not show it, so nobody could correct it there."""
    provider = make_notification_provider(
        config={"post_url": HOOK, "custom_message": 5}
    )
    db.add(provider)
    await db.flush()
    form = _posted(
        (await web.get(f"/notification-providers/{provider.id}/edit-form")).text
    )

    saved = await web.post(f"/notification-providers/{provider.id}/update", data=form)

    assert saved.status_code == 200, saved.text
    assert "custom_message" not in (await _stored(db)).config


@pytest.mark.parametrize("headers", ["{not json", "[1]"])
async def test_headers_that_are_no_json_object_are_refused(
    db: AsyncSession, web: AsyncClient, headers: str
) -> None:
    refused = await web.post(
        "/notification-providers/create",
        data={
            "provider_type": "webhook",
            "friendly_name": "w",
            "config_post_url": HOOK,
            "config_additional_headers": headers,
        },
    )

    assert refused.status_code == 422, refused.text
    assert "additional_headers" in refused.text


async def test_the_form_draws_a_stored_text_false_as_unticked(
    db: AsyncSession, web: AsyncClient
) -> None:
    provider = make_notification_provider(
        config={"post_url": HOOK, "verify_ssl": "false"}
    )
    db.add(provider)
    await db.flush()

    drawn = await web.get(f"/notification-providers/{provider.id}/edit-form")

    assert "config_verify_ssl" not in _posted(drawn.text)


async def test_a_json_setting_stored_as_none_is_drawn_empty(
    db: AsyncSession, web: AsyncClient
) -> None:
    config = {"url": HOOK, "additional_headers": None}
    provider = make_notification_provider(provider_type="webhook", config=config)
    db.add(provider)
    await db.flush()
    form = await web.get(f"/notification-providers/{provider.id}/edit-form")
    assert form.status_code == 200
    drawn = re.search(
        r'<textarea[^>]*name="config_additional_headers"[^>]*>(.*?)</', form.text, re.S
    )
    # A browser drops the line break right after the tag.
    assert drawn is not None and drawn[1].removeprefix("\n") == ""


async def test_an_edit_that_changes_nothing_keeps_the_password(
    db: AsyncSession, web: AsyncClient
) -> None:
    config = {
        "hostname": "smtp.example.test",
        "port": 465,
        "security": "ssl",
        "ignore_tls_error": True,
        "username": "ops",
        "password": "invented-00123",
        "from_email": "a@example.test",
        "to_email": "b@example.test",
        "timeout_seconds": 30,
    }
    provider = make_notification_provider(provider_type="email", config=config)
    db.add(provider)
    await db.flush()
    page = await web.get(f"/notification-providers/{provider.id}/edit-form")

    saved = await web.post(
        f"/notification-providers/{provider.id}/update", data=_posted(page.text)
    )

    assert saved.status_code == 200, saved.text
    assert (await _stored(db)).config == config
