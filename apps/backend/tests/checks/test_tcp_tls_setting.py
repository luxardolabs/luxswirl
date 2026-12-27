"""TLS on a tcp check: set by every path, kept by a clone and an export, asked only of
an agent that can do it, and its certificate watched by the expiry alert."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.agent_features import needed_features
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_TCP_TLS
from fixtures.alert_scene import Wire, open_wire
from fixtures.check_runs import add_agent, api, orders, token_of
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outbox import deliver_in
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _agent(db: AsyncSession, *, able: bool = True) -> Agent:
    features = [f for f in AGENT_FEATURES if able or f != FEATURE_TCP_TLS]
    agent = make_agent(features=features)
    db.add(agent)
    await db.flush()
    return agent


def _body(agent_id: UUID, **fields: Any) -> dict[str, Any]:
    return {
        "agent_id": str(agent_id),
        "display_name": "broker",
        "check_type": "tcp",
        "target": "broker.example.com:8883",
        "tls": True,
        **fields,
    }


async def _api(db: AsyncSession, method: str, path: str, body: Any = None) -> Any:
    _, token = await make_mcp_token(db, "editor", ["*"])
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        return await client.request(method, path, json=body)


async def test_it_is_set_kept_and_switched_off(db: AsyncSession) -> None:
    agent = await _agent(db)
    made = await _api(db, "POST", CHECKS, _body(agent.id))
    assert made.status_code == 201, made.text
    check = api_body(made)
    assert check["tls"] is True

    clone = await _api(
        db, "POST", f"{CHECKS}/{check['id']}/clone", {"display_name": "copy"}
    )
    assert api_body(clone)["tls"] is True
    row = await db.scalar(select(Check).where(Check.display_name == "copy"))
    assert row is not None

    renamed = await _api(
        db, "PATCH", f"{CHECKS}/{check['id']}", {"display_name": "mqtt"}
    )
    assert api_body(renamed)["tls"] is True
    off = await _api(db, "PATCH", f"{CHECKS}/{check['id']}", {"tls": False})
    assert api_body(off)["tls"] is False
    # Another type has none, whatever it was sent.
    http = await _api(
        db,
        "PATCH",
        f"{CHECKS}/{api_body(clone)['id']}",
        {"check_type": "http", "target": "https://broker.example.com"},
    )
    assert api_body(http)["tls"] is None


async def test_the_tool_and_the_export_name_it(db: AsyncSession) -> None:
    agent = await _agent(db)
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        assert (await mcp.call("create_check", _body(agent.id)))["tls"] is True
    exported = await CheckTransferCoreService.export_document(db, agent.id)
    assert '"tls":true' in exported.model_dump_json().replace(" ", "")


async def test_an_agent_that_cannot_is_never_asked(db: AsyncSession) -> None:
    old = await _agent(db, able=False)
    refused = await _api(db, "POST", CHECKS, _body(old.id))
    assert refused.status_code == 422
    assert "TLS on a TCP check" in refused.json()["message"]
    plain = await _api(db, "POST", CHECKS, _body(old.id, tls=False))
    assert plain.status_code == 201, plain.text


async def test_the_form_shows_and_saves_it(db: AsyncSession) -> None:
    agent = await _agent(db)
    form = {
        **_body(agent.id),
        "tls": ["false", "true"],
        "interval": "60",
        "timeout_seconds": "5",
        "enabled": "true",
    }
    async with web_client_as(db, "editor") as web:
        made = await web.post("/checks/create", data=form)
        assert made.status_code in (200, 204), made.text
        check = await db.scalar(select(Check))
        assert check is not None and check.tls is True
        edit = (await web.get(f"/checks/{check.id}/edit-form")).text
    box = edit[edit.index('id="tcp-tls"') - 300 : edit.index('id="tcp-tls"') + 300]
    assert "checked" in box


async def test_its_certificate_is_watched(db: AsyncSession, wire: Wire) -> None:
    agent = await _agent(db)
    check = api_body(await _api(db, "POST", CHECKS, _body(agent.id)))
    alert = make_alert(
        is_global=True,
        trigger_type="ssl_cert_expiry",
        trigger_config={"thresholds": [30]},
    )
    provider = make_notification_provider(
        config={"post_url": "https://example.test/hook"}
    )
    db.add_all([alert, provider])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
    )
    await db.flush()
    expires = (utc_now() + timedelta(days=5, hours=1)).strftime("%b %d %H:%M:%S %Y GMT")
    result = CheckResultCreate.model_validate(
        {
            "check_id": check["id"],
            "display_name": "broker",
            "check_type": "tcp",
            "target": check["target"],
            "timestamp": utc_now(),
            "success": True,
            "latency_ms": 2.0,
            "metrics": {
                "tcp": {"tls_ms": 9.0, "tls_version": "TLSv1.3"},
                "response": {
                    "ssl_certificate": {
                        "expiration_date": expires,
                        "valid_from": expires,
                        "issuer": "home",
                        "subject": "broker",
                    }
                },
            },
        }
    )
    await CheckResultCoreService.process_agent_report(
        db,
        AgentReportRequest(agent_id=agent.id, checks=[result]),
        verified_key_hash=agent.api_key_hash,
    )
    await deliver_in(db)
    ((_, told),) = wire.got
    assert told.detail is not None and "5 days" in told.detail
    # The subject says what the alert found, not that the port is up.
    assert told.subject.startswith("\u26a0") and "broker" in told.subject
    assert told.subject.endswith(" - expires in 5 days"), told.subject
    assert told.job_output is None
    async with web_client_as(db, "viewer") as web:
        assert "SSL Certificate" in (await web.get(f"/check/{check['id']}")).text


@pytest.mark.parametrize(
    ("check_type", "config", "needs"),
    [
        ("tcp", {"tls": True}, {FEATURE_TCP_TLS}),
        ("http", {"tls": True}, set()),
        ("tcp", {"accepted_statuses": ["2xx"]}, set()),
    ],
)
def test_a_setting_another_type_left_behind_asks_for_nothing(
    check_type: str, config: dict[str, Any], needs: set[str]
) -> None:
    """A release that does not know a setting keeps it as it changes the type."""
    assert needed_features(check_type, config, None) == needs


@pytest.mark.parametrize(
    ("held", "left_behind", "becomes"),
    [
        ("tcp", {"accepted_statuses": ["200", "401"]}, "http"),
        ("http", {"tls": True}, "tcp"),
    ],
)
async def test_a_change_of_type_takes_up_no_setting_left_behind(
    db: AsyncSession, held: str, left_behind: dict[str, Any], becomes: str
) -> None:
    """Its agent is too old for the setting, and would be served the check no more."""
    agent = make_agent(features=[])
    db.add(agent)
    await db.flush()
    targets = {"tcp": "b.example.com:80", "http": "https://b.example.com"}
    check = make_check(
        agent_id=agent.id,
        check_type=held,
        target=targets[held],
        check_config=left_behind,
    )
    db.add(check)
    await db.flush()
    await CheckCoreService.update_check(
        db,
        check.id,
        CheckUpdate(check_type=becomes, target=targets[becomes]),
        actor_is_admin=False,
    )
    await db.refresh(check)
    assert check.check_type == becomes
    assert not left_behind.keys() & (check.check_config or {}).keys()
    assert check.needed_features == frozenset()


@pytest.mark.parametrize("left", [{}, {"accepted_statuses": ["200", "401"]}])
async def test_a_rule_a_type_change_sends_is_judged_as_new(
    db: AsyncSession, left: dict[str, Any]
) -> None:
    """Whatever was left there: an agent too old for it would be served the check no
    more, and nobody told."""
    agent = make_agent(features=[])
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        check_type="tcp",
        target="b.example.com:80",
        check_config=dict(left),
    )
    db.add(check)
    await db.flush()
    refused = await _api(
        db,
        "PATCH",
        f"{CHECKS}/{check.id}",
        {
            "check_type": "http",
            "target": "https://b.example.com",
            "accepted_statuses": ["200", "401"],
        },
    )
    assert refused.status_code == 422, refused.text


@pytest.mark.parametrize(
    "left", [{"accepted_statuses": ["200", "401"]}, {"expected_status": 503}]
)
@pytest.mark.parametrize("path", ["clone", "form"])
async def test_a_copy_and_the_form_take_up_no_status_left_behind(
    db: AsyncSession, path: str, left: dict[str, Any]
) -> None:
    agent = make_agent(features=[])
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        check_type="tcp",
        target="b.example.com:80",
        check_config=dict(left),
    )
    db.add(check)
    await db.flush()
    if path == "form":
        async with web_client_as(db, "editor") as web:
            form = (await web.get(f"/checks/{check.id}/edit-form")).text
        (field,) = re.findall(r'<input[^>]*\sname="expected_status"[^>]*>', form)
        assert 'value="200"' in field
        return
    body = {
        "display_name": "copy",
        "check_type": "http",
        "target": "https://b.example.com",
    }
    copied = await _api(db, "POST", f"{CHECKS}/{check.id}/clone", body)
    assert copied.status_code == 201, copied.text
    made = api_body(copied)
    assert made["accepted_statuses"] is None
    assert made["expected_status"] != 503


async def test_a_try_asks_for_tls_and_an_older_agent_is_told_of_it(
    db: AsyncSession,
) -> None:
    """A check tried before it is saved, or a saved one run now, as it runs later."""
    agent = await add_agent(db)
    old = await add_agent(
        db, features=[f for f in AGENT_FEATURES if f != FEATURE_TCP_TLS]
    )
    editor = await token_of(db, "editor")
    async with api() as client:
        tried = await client.post(
            f"{CHECKS}/test", json=_body(agent.id), headers=editor
        )
        assert tried.status_code == 202, tried.text
        refused = await client.post(
            f"{CHECKS}/test", json=_body(old.id), headers=editor
        )
        assert refused.status_code == 422
        assert "cannot do TLS on a TCP check" in refused.json()["message"]
        plain = await client.post(
            f"{CHECKS}/test", json=_body(old.id, tls=False), headers=editor
        )
        assert plain.status_code == 202, plain.text

        saved = await client.post(CHECKS, json=_body(agent.id), headers=editor)
        # Asked by somebody else: the agent takes one of a person's runs at a time.
        ran = await client.post(
            f"{CHECKS}/{api_body(saved)['id']}/run",
            json={},
            headers=await token_of(db, "editor"),
        )
        assert ran.status_code == 202, ran.text
        asked = [order["check"]["tls"] for order in await orders(client, agent.id)]
    assert asked == [True, True]
