"""A pending agent's heartbeat is proved by its own recovery secret alone.

Round trips through regenerate and revoke, the refusal every credential
shape gets, and what each refusal spends of the pending budget.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from app.shared.agent_protocol import (
    AGENT_KEY_REFUSED,
    RECOVERY_SECRET_REFUSED,
    REFUSAL_HEADER,
)
from fixtures.envelope import api_body
from fixtures.factories import make_agent
from httpx import ASGITransport, AsyncClient
from limits import parse
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HB = "/api/v1/agent/heartbeat"


@pytest_asyncio.fixture
async def client(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


@pytest_asyncio.fixture
async def reg(db: AsyncSession) -> str:
    _, token = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="adv436"), created_by="tests"
    )
    return token


def _beat(agent_id: str, **extra: object) -> dict[str, object]:
    return {
        "agent_id": agent_id,
        "timestamp": utc_now().isoformat(),
        "status": "online",
        **extra,
    }


async def _register(client: AsyncClient, reg: str) -> tuple[str, str]:
    resp = await client.post(
        "/api/v1/agent/register",
        json={"hostname": "adv-host", "tags": ["role:web"]},
        headers={"Authorization": f"Bearer {reg}"},
    )
    assert resp.status_code == 201, resp.text
    return str(api_body(resp)["agent_id"]), api_body(resp)["recovery_secret"]


async def _recover(client: AsyncClient, agent_id: str, reg: str, secret: str):
    return await client.post(
        f"/api/v1/agent/{agent_id}/recover-key",
        headers={"Authorization": f"Bearer {reg}", "X-Agent-Recovery-Secret": secret},
    )


# 1. Regenerate, end to end over HTTP, with the headers this tree's agent sends.
async def test_regenerate_round_trip_recovers_and_spends_no_budget(
    client: AsyncClient, db: AsyncSession, reg: str
) -> None:
    agent_id, secret = await _register(client, reg)
    _, key = await AgentCoreService.approve_agent(
        db, UUID(agent_id), actor_is_admin=True
    )
    await db.flush()
    limiter.reset()
    await AgentKeyCoreService.regenerate_agent_key(db, UUID(agent_id))
    await db.flush()
    allowed = parse(settings.security.registration_rate_limit).amount

    # The agent keeps sending the old key alone until it reads the mark; many
    # of those must never spend the pending budget.
    alone = [
        await client.post(
            HB, json=_beat(agent_id), headers={"Authorization": f"Bearer {key}"}
        )
        for _ in range(allowed + 2)
    ]
    assert {a.status_code for a in alone} == {401}
    assert {a.headers[REFUSAL_HEADER] for a in alone} == {AGENT_KEY_REFUSED}

    with_secret = await client.post(
        HB,
        json=_beat(agent_id),
        headers={"Authorization": f"Bearer {key}", "X-Agent-Recovery-Secret": secret},
    )
    assert with_secret.status_code == 200, with_secret.text
    assert api_body(with_secret)["agent_key_accepted"] is False

    recovered = await _recover(client, agent_id, reg, secret)
    assert recovered.status_code == 200, recovered.text
    new_key = api_body(recovered)["api_key"]

    again = await client.post(
        HB, json=_beat(agent_id), headers={"Authorization": f"Bearer {new_key}"}
    )
    assert again.status_code == 200, again.text
    assert api_body(again)["agent_key_accepted"] is True


# 2. Revoke, end to end: the install registers again and its new pending agent
# heartbeats with the headers the agent sends after `register_again_after_revoke`
# (registration key in Authorization, new secret), then is approved and keyed.
async def test_revoke_round_trip_reregisters_and_new_agent_heartbeats(
    client: AsyncClient, db: AsyncSession, reg: str
) -> None:
    agent_id, secret = await _register(client, reg)
    _, key = await AgentCoreService.approve_agent(
        db, UUID(agent_id), actor_is_admin=True
    )
    await db.flush()
    limiter.reset()
    await AgentKeyCoreService.revoke_agent_key(db, UUID(agent_id))
    await db.flush()

    alone = await client.post(
        HB, json=_beat(agent_id), headers={"Authorization": f"Bearer {key}"}
    )
    assert alone.status_code == 401
    assert alone.headers[REFUSAL_HEADER] == AGENT_KEY_REFUSED

    with_secret = await client.post(
        HB,
        json=_beat(agent_id),
        headers={"Authorization": f"Bearer {key}", "X-Agent-Recovery-Secret": secret},
    )
    assert with_secret.status_code == 401
    assert with_secret.headers[REFUSAL_HEADER] == RECOVERY_SECRET_REFUSED

    refused = await _recover(client, agent_id, reg, secret)
    assert refused.status_code == 401
    assert refused.headers[REFUSAL_HEADER] == RECOVERY_SECRET_REFUSED

    limiter.reset()
    new_id, new_secret = await _register(client, reg)
    pending = await client.post(
        HB,
        json=_beat(new_id),
        headers={
            "Authorization": f"Bearer {reg}",
            "X-Agent-Recovery-Secret": new_secret,
        },
    )
    assert pending.status_code == 200, pending.text
    assert api_body(pending)["approval_status"] == "pending"

    await AgentCoreService.approve_agent(db, UUID(new_id), actor_is_admin=True)
    await db.flush()
    told = await client.post(
        HB,
        json=_beat(new_id),
        headers={
            "Authorization": f"Bearer {reg}",
            "X-Agent-Recovery-Secret": new_secret,
        },
    )
    assert told.status_code == 200, told.text
    assert "recover-key" in (api_body(told)["message"] or "")
    got = await _recover(client, new_id, reg, new_secret)
    assert got.status_code == 200, got.text
    keyed = await client.post(
        HB,
        json=_beat(new_id),
        headers={"Authorization": f"Bearer {api_body(got)['api_key']}"},
    )
    assert keyed.status_code == 200 and api_body(keyed)["agent_key_accepted"] is True


# 3. No mark, status or body tells agent states apart for a secret-less
# heartbeat with a token that is not in the agent-key format.
async def test_secret_less_refusal_is_the_same_whatever_the_agent_state(
    client: AsyncClient, db: AsyncSession, reg: str
) -> None:
    approved_id, _ = await _register(client, reg)
    await AgentCoreService.approve_agent(db, UUID(approved_id), actor_is_admin=True)
    pending_id, _ = await _register(client, reg)
    voided_id, _ = await _register(client, reg)
    await AgentKeyCoreService.revoke_agent_key(db, UUID(voided_id))
    pre_secret = make_agent(approval_status="pending")
    pre_secret_approved = make_agent(approval_status="pending")
    db.add_all([pre_secret, pre_secret_approved])
    await db.flush()
    await AgentCoreService.approve_agent(
        db, pre_secret_approved.id, actor_is_admin=True
    )
    await db.flush()
    limiter.reset()

    shapes = {}
    for name, aid in {
        "approved": approved_id,
        "pending": pending_id,
        "voided": voided_id,
        "pre_secret": str(pre_secret.id),
        "pre_secret_approved": str(pre_secret_approved.id),
    }.items():
        r = await client.post(
            HB, json=_beat(aid), headers={"Authorization": f"Bearer {reg}"}
        )
        body = r.json()
        body.pop("request_id", None)
        shapes[name] = (r.status_code, r.headers.get(REFUSAL_HEADER), str(body))
    assert len(set(shapes.values())) == 1, shapes


# 4. No Authorization shape lets a secret-less heartbeat write onto a pending row.
@pytest.mark.parametrize(
    "auth",
    [
        None,
        "Bearer",
        "Basic Zm9vOmJhcg==",
        "bearer luxswirl_ak_x",
        "Bearer  luxswirl_ak_x",
        "Bearer luxswirl_ak_ extra",
        "Bearer REG",
    ],
)
async def test_no_authorization_shape_drives_a_pending_agent(
    client: AsyncClient, db: AsyncSession, reg: str, auth: str | None
) -> None:
    for pending_row in (True, False):
        if pending_row:
            aid, _ = await _register(client, reg)
        else:
            row = make_agent(approval_status="pending", hostname="adv-host")
            db.add(row)
            await db.flush()
            aid = str(row.id)
        limiter.reset()
        headers = {}
        if auth is not None:
            headers["Authorization"] = auth.replace("REG", reg)
        r = await client.post(HB, json=_beat(aid, hostname="hijacked"), headers=headers)
        agent = await db.get(Agent, UUID(aid))
        assert agent is not None
        await db.refresh(agent)
        assert r.status_code in (401, 429), (auth, r.status_code, r.text)
        assert agent.hostname == "adv-host"


# 5. Agent-key-format refusals spend nothing: after many, the right secret still
# gets in (the budget is not bypassed the other way either: see 6).
async def test_agent_key_format_refusals_do_not_lock_out_the_pending_agent(
    client: AsyncClient, reg: str
) -> None:
    aid, secret = await _register(client, reg)
    limiter.reset()
    allowed = parse(settings.security.registration_rate_limit).amount
    for _ in range(allowed * 3):
        r = await client.post(
            HB, json=_beat(aid), headers={"Authorization": "Bearer luxswirl_ak_nope"}
        )
        assert r.status_code == 401 and r.headers[REFUSAL_HEADER] == AGENT_KEY_REFUSED
    ok = await client.post(
        HB, json=_beat(aid), headers={"X-Agent-Recovery-Secret": secret}
    )
    assert ok.status_code == 200, ok.text


# 6. A wrong secret behind an agent-key-format bearer is budgeted (no bypass of
# the guess budget by dressing the guess as an agent key).
async def test_secret_guesses_behind_an_agent_key_bearer_are_budgeted(
    client: AsyncClient, reg: str
) -> None:
    aid, _ = await _register(client, reg)
    limiter.reset()
    allowed = parse(settings.security.registration_rate_limit).amount
    codes = [
        (
            await client.post(
                HB,
                json=_beat(aid),
                headers={
                    "Authorization": "Bearer luxswirl_ak_nope",
                    "X-Agent-Recovery-Secret": f"luxswirl_rs_{i:064x}",
                },
            )
        ).status_code
        for i in range(allowed + 1)
    ]
    assert codes == [401] * allowed + [429], codes
