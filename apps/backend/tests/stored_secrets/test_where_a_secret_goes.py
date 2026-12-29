"""A stored secret reaches the agents it names, for the origins it names, and nobody
who could stand in for either."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import CredentialAttempt, limiter
from app.core.recovery_secret import recovery_secret_digest
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_SECRETS
from fixtures.envelope import api_body
from fixtures.factories import make_check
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
    served,
)

pytestmark = pytest.mark.integration

SECRET = "what-the-agent-proves-itself-with"


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def test_the_agent_that_runs_the_check_is_given_the_value_beside_it(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    made = await make_login(admin, agent)
    assert made.status_code == 201, made.text
    assert "secrets" not in api_body(made)

    check = await served(db, agent)

    assert check["connection_string"] == LOGIN
    assert check["secrets"] == [
        {
            "name": "db",
            "value": VALUE,
            "origins": ["postgresql://db.example.test"],
            "allow_unverified_tls": False,
            "refused": None,
        }
    ]
    assert VALUE not in (await admin.get(f"{CHECKS}/{check['id']}")).text


async def test_a_check_for_another_place_is_refused(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)

    for elsewhere in (
        "postgresql://monitor:{{secret:db}}@evil.example.test/app",
        "postgresql://monitor:{{secret:db}}@db.example.test:5433/app",
        "mysql://monitor:{{secret:db}}@db.example.test/app",
    ):
        refused = await make_login(
            admin,
            agent,
            connection_string=elsewhere,
            check_type=elsewhere.split(":")[0].replace("postgresql", "postgres"),
        )
        assert refused.status_code == 422, refused.text
        assert "db" in refused.json()["message"]


async def test_a_login_that_asks_for_less_than_verified_tls_needs_leave(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    plain = LOGIN + "?sslmode=disable"

    refused = await make_login(admin, agent, connection_string=plain)
    assert refused.status_code == 422, refused.text
    assert "TLS" in refused.json()["message"]

    leave = await admin.patch(
        f"{SECRETS}/{secret['id']}",
        json={"allow_unverified_tls": True, "secret_value": VALUE},
    )
    assert leave.status_code == 200, leave.text
    made = await make_login(admin, agent, connection_string=plain)
    assert made.status_code == 201, made.text
    assert (await given(db, agent))["allow_unverified_tls"] is True


async def test_only_an_agent_the_secret_names_is_given_it(db: AsyncSession) -> None:
    admin, agent, other = await caller(db), await holder(db), await holder(db, "other")
    await make_secret(admin, agent)

    refused = await make_login(admin, other)
    assert refused.status_code == 422, refused.text
    assert "other" in refused.json()["message"]

    check = api_body(await make_login(admin, agent))
    check_id = UUID(check["id"])
    moved = await CheckCoreService.bulk_modify(
        db, [check_id], CheckUpdate(), other.id, actor_is_admin=True
    )
    assert moved["failure_count"] == 1
    assert "other" in moved["errors"][0]
    row = await CheckCoreService.get_check_by_id(db, check_id)
    row.agent_id = other.id
    await db.flush()
    await db.refresh(row, ["agent"])
    withheld = await given(db, other)
    assert withheld["value"] is None
    assert "agent" in withheld["refused"]


async def test_an_agent_whose_key_a_person_saw_is_given_nothing(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    await make_login(admin, agent)

    await AgentKeyCoreService.regenerate_agent_key(db, agent.id)
    withheld = await given(db, agent)
    assert withheld["value"] is None
    assert "key" in withheld["refused"]

    # The agent, refused with its old key, fetches one of its own: nobody saw it.
    agent.recovery_secret_hash = recovery_secret_digest(SECRET)
    agent.approval_status = "active"
    await db.flush()
    await AgentKeyCoreService.recover_agent_key(
        db, agent.id, SECRET, CredentialAttempt((), (), 0, limiter.limiter)
    )
    await db.flush()
    assert (await given(db, agent))["value"] == VALUE

    await AgentKeyCoreService.revoke_agent_key(db, agent.id)
    await AgentKeyCoreService.generate_agent_key(db, agent.id)
    assert (await given(db, agent))["value"] is None
    late = await make_secret(admin, agent, name="later")
    assert late.status_code == 422, late.text


async def test_an_agent_that_runs_scripts_is_given_only_what_scripts_may_read(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    await make_login(admin, agent)
    script = make_check(
        agent_id=agent.id,
        check_type="synthetic",
        enabled=False,
        script_code="async def run_check(page): return {}",
    )
    db.add(script)
    await db.flush()

    async def login() -> dict[str, Any]:
        listed = await CheckApiCoreService.check_list_for_agent(
            db,
            agent.id,
            verified_key_hash=agent.api_key_hash,
            features=AGENT_FEATURES,
        )
        ((held,),) = [
            check["secrets"]
            for check in listed.model_dump(mode="json")["checks"]
            if check["check_type"] == "postgres"
        ]
        return held

    withheld = await login()
    assert withheld["value"] is None
    assert "script" in withheld["refused"]
    await admin.patch(
        f"{SECRETS}/{secret['id']}",
        json={"allow_scripts": True, "secret_value": VALUE},
    )
    assert (await login())["value"] == VALUE


async def test_an_agent_that_does_not_know_secrets_is_never_sent_the_reference(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    await make_login(admin, agent)
    with pytest.raises(ValueError, match="not enough values"):
        await served(
            db, agent, tuple(f for f in AGENT_FEATURES if f != FEATURE_SECRETS)
        )

    agent.features = [f for f in AGENT_FEATURES if f != FEATURE_SECRETS]
    await db.flush()
    refused = await make_login(admin, agent)
    assert refused.status_code == 422, refused.text
    assert "https" in refused.json()["message"]


async def test_with_authentication_off_there_are_no_secrets(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    await make_login(admin, agent)

    monkeypatch.setattr(settings.security, "auth_enabled", False)

    assert (await given(db, agent))["value"] is None
    assert (await make_secret(admin, agent, name="more")).status_code == 422
