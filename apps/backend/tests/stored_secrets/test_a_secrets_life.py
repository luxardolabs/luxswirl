"""A stored secret changed, narrowed, deleted, exported and re-encrypted."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.crud.encrypted_value_crud import ENCRYPTED_TABLES
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.envelope import api_body
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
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


async def test_a_new_value_takes_the_old_ones_place_and_its_agents_reload(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    await make_login(admin, agent)
    agent.checks_updated_at = None
    await db.flush()

    changed = await admin.patch(
        f"{SECRETS}/{secret['id']}", json={"secret_value": "another-value-1"}
    )

    assert changed.status_code == 200, changed.text
    assert api_body(changed)["value_set_at"] > secret["value_set_at"]
    assert (await given(db, agent))["value"] == "another-value-1"
    await db.refresh(agent)
    assert agent.checks_updated_at is not None


async def test_a_new_place_for_a_secret_needs_its_value_again(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    one = f"{SECRETS}/{secret['id']}"
    wider = [*secret["origins"], "postgresql://evil.example.test"]

    for widening in (
        {"origins": wider},
        {"allow_unverified_tls": True},
        {"allow_scripts": True},
    ):
        refused = await admin.patch(one, json=widening)
        assert refused.status_code == 422, refused.text
        assert "secret_value" in refused.json()["message"]
    assert (
        await admin.patch(one, json={"origins": wider, "secret_value": VALUE})
    ).status_code == 200
    narrowed = await admin.patch(one, json={"origins": secret["origins"]})
    assert narrowed.status_code == 200, narrowed.text


async def test_narrowing_a_secret_withholds_it_from_the_checks_it_leaves(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    await make_login(admin, agent)

    await admin.patch(
        f"{SECRETS}/{secret['id']}",
        json={"origins": ["postgresql://new.example.test"], "secret_value": VALUE},
    )

    withheld = await given(db, agent)
    assert withheld["value"] is None
    assert withheld["refused"]


async def test_a_secret_in_use_is_not_deleted(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    check = api_body(await make_login(admin, agent))
    one = f"{SECRETS}/{secret['id']}"
    assert api_body(await admin.get(one))["check_count"] == 1

    refused = await admin.delete(one)
    assert refused.status_code == 409, refused.text
    assert "1 check" in refused.json()["message"]

    plain = await admin.patch(
        f"{CHECKS}/{check['id']}",
        json={"connection_string": "postgresql://db.example.test/app"},
    )
    assert plain.status_code == 200, plain.text
    assert (await admin.delete(one)).status_code == 204
    gone = await make_login(admin, agent)
    assert gone.status_code == 422
    assert "db" in gone.json()["message"]


async def test_deleting_its_check_or_agent_frees_a_secret(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    check = api_body(await make_login(admin, agent))
    assert (await admin.delete(f"{CHECKS}/{check['id']}")).status_code == 204
    one = f"{SECRETS}/{secret['id']}"
    assert api_body(await admin.get(one))["check_count"] == 0

    await db.delete(agent)
    await db.flush()
    db.expire_all()
    assert api_body(await admin.get(one))["agent_ids"] == []


async def test_an_export_names_the_secret_and_an_import_needs_it(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    check = api_body(await make_login(admin, agent))

    document = await CheckTransferCoreService.export_document(db, agent.id)
    exported = document.model_dump(mode="json", exclude_unset=True)
    assert exported["checks"][0]["connection_string"] == LOGIN
    assert VALUE not in document.model_dump_json()

    await admin.delete(f"{CHECKS}/{check['id']}")
    await admin.delete(f"{SECRETS}/{secret['id']}")
    missing = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, exported["checks"], False, actor_is_admin=True
    )
    assert missing["created"] == 0
    assert "db" in missing["errors"][0]["error"]

    await make_secret(admin, agent)
    made = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, exported["checks"], False, actor_is_admin=True
    )
    assert (made["created"], made["errors"]) == (1, [])
    assert (await given(db, agent))["value"] == VALUE


def test_the_start_check_and_a_key_change_cover_the_value() -> None:
    assert ENCRYPTED_TABLES["stored_secrets"] == ("value",)
