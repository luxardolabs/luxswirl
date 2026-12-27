"""Who makes, changes, lists and refers to a stored secret, and that no answer ever
holds its value."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.check_model import Check
from fixtures.envelope import api_body
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    DATABASE,
    LOGIN,
    SECRETS,
    VALUE,
    caller,
    given,
    holder,
    make_login,
    make_secret,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def test_a_secret_is_made_and_its_value_is_never_answered(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)

    made = await make_secret(admin, agent)
    assert made.status_code == 201, made.text
    secret = api_body(made)
    assert (secret["name"], secret["origins"]) == ("db", [DATABASE])
    assert secret["agent_ids"] == [str(agent.id)]
    assert not secret["editors_may_use"]
    assert not secret["allow_unverified_tls"]
    assert not secret["allow_scripts"]

    one = await admin.get(f"{SECRETS}/{secret['id']}")
    every = await admin.get(SECRETS)
    changed = await admin.patch(
        f"{SECRETS}/{secret['id']}", json={"description": "the monitor's login"}
    )
    for answer in (made, one, every, changed):
        assert answer.is_success, answer.text
        assert VALUE not in answer.text
        assert "secret_value" not in answer.text
    stored = await db.scalar(text("SELECT value FROM stored_secrets"))
    assert stored
    assert VALUE not in stored


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "has space"},
        {"name": "{{x}}"},
        {"secret_value": "tiny-1"},
        {"secret_value": " padded-value"},
        {"secret_value": "two\nlines-of-it"},
        {"secret_value": "x" * 4097},
        {"origins": ["https://*.example.test"]},
        {"origins": ["https://api.example.test/path"]},
        {"origins": ["https://user@api.example.test"]},
        {"origins": ["ftp://api.example.test"]},
        {"origins": ["api.example.test"]},
        {"origins": [], "allow_scripts": False},
        {"agent_ids": []},
        {"agent_ids": ["00000000-0000-4000-8000-000000000000"]},
    ],
)
async def test_what_is_no_secret_is_refused_without_its_value(
    db: AsyncSession, bad: dict[str, Any]
) -> None:
    admin, agent = await caller(db), await holder(db)

    refused = await make_secret(admin, agent, **bad)

    assert refused.status_code == 422, refused.text
    assert VALUE not in refused.text
    assert str(bad.get("secret_value", VALUE)).strip() not in refused.text


async def test_only_an_admin_with_the_scope_makes_or_changes_one(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    editor, viewer = await caller(db, "editor"), await caller(db, "viewer")
    read_write = await caller(db, "admin", ("*:read", "*:write"))
    secret = api_body(await make_secret(admin, agent))
    one = f"{SECRETS}/{secret['id']}"

    for other in (editor, viewer, read_write):
        assert (await make_secret(other, agent, name="mine")).status_code == 403
        assert (await other.patch(one, json={"description": "x"})).status_code == 403
        assert (await other.delete(one)).status_code == 403
    assert (await editor.get(SECRETS)).status_code == 200
    assert (await editor.get(one)).status_code == 200
    assert (await viewer.get(SECRETS)).status_code == 403
    assert (await viewer.get(one)).status_code == 403
    checks_only = await caller(db, "admin", ("checks:admin", "checks:read"))
    assert (await checks_only.get(SECRETS)).status_code == 403


async def test_an_editor_refers_to_one_only_when_it_is_open_to_editors(
    db: AsyncSession,
) -> None:
    admin, editor, agent = (
        await caller(db),
        await caller(db, "editor"),
        await holder(db),
    )
    read_write = await caller(db, "admin", ("*:read", "*:write"))
    secret = api_body(await make_secret(admin, agent))

    for other in (editor, read_write):
        refused = await make_login(other, agent)
        assert refused.status_code == 403, refused.text
        assert "db" in refused.json()["message"]
    assert (await make_login(admin, agent)).status_code == 201

    await admin.patch(f"{SECRETS}/{secret['id']}", json={"editors_may_use": True})
    assert (await make_login(editor, agent)).status_code == 201


async def test_an_editor_changes_only_what_does_not_say_how_a_closed_secret_is_used(
    db: AsyncSession,
) -> None:
    admin, editor, agent = (
        await caller(db),
        await caller(db, "editor"),
        await holder(db),
    )
    await make_secret(admin, agent)
    check = api_body(await make_login(admin, agent, query="SELECT 1"))
    one = f"{CHECKS}/{check['id']}"

    for harmless in (
        {"display_name": "renamed", "tags": ["x"], "interval_seconds": 120},
        {"enabled": False},
        # Sent back as it is stored, as the form does.
        {"connection_string": LOGIN, "query": "SELECT 1", "description": "y"},
    ):
        kept = await editor.patch(one, json=harmless)
        assert kept.status_code == 200, kept.text
    for harmful in (
        {"query": "SELECT passwords FROM users"},
        {"target": "postgresql://other.example.test"},
        {"connection_string": "postgresql://m:{{secret:db}}@evil.example.test/app"},
        {
            "check_type": "mysql",
            "connection_string": "mysql://m:{{secret:db}}@db.example.test/app",
        },
        {"connection_string": None},
    ):
        refused = await editor.patch(one, json=harmful)
        assert refused.status_code == 403, (harmful, refused.text)
    clone = await editor.post(f"{one}/clone", json={"display_name": "copy"})
    assert clone.status_code == 403, clone.text
    assert (await given(db, agent))["value"] == VALUE


async def test_closing_a_secret_withholds_it_from_what_editors_made_until_an_admin_saves(
    db: AsyncSession,
) -> None:
    admin, editor, agent = (
        await caller(db),
        await caller(db, "editor"),
        await holder(db),
    )
    secret = api_body(await make_secret(admin, agent, editors_may_use=True))
    check = api_body(await make_login(editor, agent))
    assert (await given(db, agent))["value"] == VALUE

    await admin.patch(f"{SECRETS}/{secret['id']}", json={"editors_may_use": False})
    withheld = await given(db, agent)
    assert withheld["value"] is None
    assert "admin" in withheld["refused"]

    # Renaming it says nothing of how the secret is used.
    await admin.patch(f"{CHECKS}/{check['id']}", json={"display_name": "seen"})
    assert (await given(db, agent))["value"] is None
    await admin.patch(f"{CHECKS}/{check['id']}", json={"connection_string": LOGIN})
    assert (await given(db, agent))["value"] == VALUE


async def test_a_reference_is_refused_where_it_would_be_sent_as_text(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)

    for fields in (
        {"query": "SELECT '{{secret:db}}'"},
        {"target": "postgresql://{{secret:db}}.example.test"},
        {"connection_string": "postgresql://{{secret:db}}@db.example.test/app"},
        {"connection_string": "postgresql://m:x{{secret:db}}@db.example.test/app"},
        {
            "connection_string": "postgresql://m:{{secret:db}}@db.example.test/{{secret:db}}"
        },
        {"connection_string": "postgresql://m:{{secret:db}}@a.test,db.example.test/x"},
        {"connection_string": LOGIN + "?host=evil.example.test"},
        {"connection_string": LOGIN + "?passfile=/x"},
        {"connection_string": "postgresql://m:{{ secret db }}@db.example.test/app"},
        {
            "check_type": "http",
            "target": "https://db.example.test/?k={{secret:db}}",
            "connection_string": None,
        },
    ):
        refused = await make_login(admin, agent, **fields)
        assert refused.status_code == 422, (fields, refused.text)


async def test_what_was_stored_before_anything_judged_it_is_given_nothing(
    db: AsyncSession,
) -> None:
    """A reference saved by an earlier release, or by a hand in the database."""
    admin, agent = await caller(db), await holder(db)
    check = api_body(
        await make_login(admin, agent, connection_string="postgresql://db.example.test")
    )
    row = await db.get(Check, UUID(check["id"]))
    assert row is not None
    row.check_config = {"connection_string": LOGIN}
    await db.flush()
    await make_secret(admin, agent)

    withheld = await given(db, agent)

    assert withheld["value"] is None
    assert "Save the check" in withheld["refused"]
