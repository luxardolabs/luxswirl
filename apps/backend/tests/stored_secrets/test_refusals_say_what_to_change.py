"""A Bearer token for an API, on an agent that also runs synthetic checks: each refusal
on the way names the one thing to change, and a save never leaves a check that could not
have its secret."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.agent_model import Agent
from app.services.core.check_api_core_service import CheckApiCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_SECRETS
from fixtures.envelope import api_body
from fixtures.factories import make_check
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    SECRETS,
    VALUE,
    caller,
    given,
    holder,
    make_secret,
)

pytestmark = pytest.mark.integration

HOME = "https://ha.example.test"
BEARER = {"Authorization": "Bearer {{secret:ha}}"}


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _home(api: AsyncClient, agent: Agent, **fields: Any) -> Response:
    return await api.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "Home Assistant API",
            "check_type": "json",
            "target": f"{HOME}/api/",
            "headers": BEARER,
            "json_path": "message",
            "expected_value": "API running.",
            **fields,
        },
    )


async def _script_on(db: AsyncSession, agent: Agent) -> None:
    db.add(
        make_check(
            agent_id=agent.id,
            display_name="login page",
            check_type="synthetic",
            script_code='async def run_check(page):\n    return {"status": "success"}',
        )
    )
    await db.flush()


async def test_the_usual_case_takes_the_secret_and_the_check(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script_on(db, agent)
    ha: dict[str, Any] = {"name": "ha", "origins": [HOME]}

    refused = await make_secret(admin, agent, **ha)
    assert refused.status_code == 422, refused.text
    said = refused.json()["message"]
    assert "edge runs synthetic checks" in said
    assert "Turn on allow_scripts" in said
    assert VALUE not in refused.text

    assert (await make_secret(admin, agent, allow_scripts=True, **ha)).is_success
    made = await _home(admin, agent)
    assert made.status_code == 201, made.text


async def test_a_check_its_agents_scripts_would_keep_from_its_secret_is_refused(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent, name="ha", origins=[HOME]))
    first = api_body(await _home(admin, agent))
    await _script_on(db, agent)

    refused = await _home(admin, agent, display_name="second")
    assert refused.status_code == 422, refused.text
    assert "turns on allow_scripts" in refused.json()["message"]
    # The one there is keeps its name and schedule open to change.
    renamed = await admin.patch(
        f"{CHECKS}/{first['id']}", json={"display_name": "home", "interval_seconds": 90}
    )
    assert renamed.status_code == 200, renamed.text

    allowed = await admin.patch(
        f"{SECRETS}/{secret['id']}", json={"allow_scripts": True, "secret_value": VALUE}
    )
    assert allowed.status_code == 200, allowed.text
    assert (await _home(admin, agent, display_name="second")).status_code == 201


async def test_a_withheld_secret_says_what_to_change(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, name="ha", origins=[HOME])
    await _home(admin, agent)
    # Its check alone is served: the script comes by a selector, from another's.
    other = await holder(db, "owner")
    db.add(
        make_check(
            agent_id=other.id,
            display_name="everywhere",
            check_type="synthetic",
            script_code='async def run_check(page):\n    return {"status": "success"}',
            assignment_mode="distribute",
            agent_selector={"agent_ids": ["edge", "owner"]},
        )
    )
    await db.flush()
    listed = await CheckApiCoreService.check_list_for_agent(
        db, agent.id, verified_key_hash=agent.api_key_hash, features=AGENT_FEATURES
    )
    (ours,) = [
        check
        for check in listed.model_dump(mode="json")["checks"]
        if check["check_type"] == "json"
    ]
    (secret,) = ours["secrets"]
    assert secret["value"] is None
    assert "turns on allow_scripts" in secret["refused"]


async def test_an_address_and_tls_say_what_to_change(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, name="ha", origins=["https://other.example.test"])
    away = await _home(admin, agent)
    assert away.status_code == 422
    assert "adds that to the secret's addresses" in away.json()["message"]
    assert HOME in away.json()["message"]

    await make_secret(admin, agent, name="ha2", origins=[HOME])
    lax = await _home(
        admin,
        agent,
        verify_ssl=False,
        headers={"Authorization": "Bearer {{secret:ha2}}"},
    )
    assert lax.status_code == 422
    assert "allows unverified TLS on the secret" in lax.json()["message"]


async def test_an_agent_over_plain_http_is_told_from_an_old_one(
    db: AsyncSession,
) -> None:
    admin = await caller(db)
    plain = await holder(db, "plain")
    old = await holder(db, "old")
    plain.features = [each for each in AGENT_FEATURES if each != FEATURE_SECRETS]
    old.features = ["accepted-statuses", "assertions", "check-runs"]
    await db.flush()
    await make_secret(admin, plain, old, name="ha", origins=[HOME])

    over_http = await _home(admin, plain)
    assert over_http.status_code == 422, over_http.text
    assert "LUXSWIRL_ALLOW_SECRETS_OVER_HTTP=true" in over_http.json()["message"]
    assert "earlier release" not in over_http.json()["message"]
    earlier = await _home(admin, old)
    assert earlier.status_code == 422
    assert "update it" in earlier.json()["message"]
    assert "LUXSWIRL_ALLOW_SECRETS_OVER_HTTP" not in earlier.json()["message"]


async def test_the_usual_case_is_given_its_token(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, name="ha", origins=[HOME])
    await _home(admin, agent)
    assert (await given(db, agent))["value"] == VALUE


async def test_a_save_beside_a_secret_kept_from_scripts_is_kept(
    db: AsyncSession,
) -> None:
    """Whether the agent runs scripts is asked before the change is written."""
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, name="ha", origins=[HOME])
    one = f"{CHECKS}/{api_body(await _home(admin, agent))['id']}"
    sent = {"headers": {**BEARER, "X-Env": "prod"}, "interval_seconds": 75}

    saved = await admin.patch(one, json=sent)
    assert saved.status_code == 200, saved.text
    await db.flush()
    db.expire_all()

    seen = api_body(await admin.get(one))
    assert {field: seen[field] for field in sent} == sent
