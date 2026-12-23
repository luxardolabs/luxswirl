"""Alerting set up over MCP alone: alert rules, notification providers and the log.

Every assertion is on the wire body, the database or the audit row, never on a
handler's return value.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import aiosmtplib
import httpx
import pytest
from app.core import rate_limit
from app.core.provider_config_mask import SHOWN_FIELDS, URL_FIELDS
from app.mcp.authorization import REGISTRY
from app.mcp.server import MCPAuthMiddleware, mcp_server
from app.mcp.tools import ALL_TOOLS
from app.models.alert_model import Alert
from app.models.enum_model import UserRole
from app.models.mcp_tool_call_model import MCPToolCall
from app.models.notification_provider_model import NotificationProvider
from app.notifications.registry import NotificationRegistry
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core import notification_core_service
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.mcp_audit_core_service import masked_arguments
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_check,
    make_check_result,
    make_notification_provider,
    make_user,
)
from fixtures.outbox import deliver_in
from httpx import ASGITransport
from jsonschema import Draft202012Validator
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from starlette.routing import Mount

pytestmark = pytest.mark.integration

APP_PASSWORD = "abcd efgh ijkl mnop"
STATUS_CHANGE = {"on_status": ["error"], "consecutive_failures": 1}


@asynccontextmanager
async def _wire() -> AsyncIterator[httpx.AsyncClient]:
    rate_limit.credential_attempts.reset()
    rate_limit.mcp_token_calls.reset()
    manager = StreamableHTTPSessionManager(
        app=mcp_server, json_response=True, stateless=True
    )
    app = Starlette(
        routes=[Mount("/mcp", app=MCPAuthMiddleware(StreamableHTTPASGIApp(manager)))]
    )
    async with (
        manager.run(),
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        yield client


async def _token(db: AsyncSession, role: str, scopes: list[str] | None = None) -> str:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=f"mcp-{role}", scopes=scopes or ["*"])
    )
    return plaintext


async def _rpc(token: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    async with _wire() as client:
        response = await client.post(
            "/mcp/",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
    body = api_body(response)
    assert "result" in body, body
    result: dict[str, Any] = body["result"]
    return result


async def _call(token: str, tool: str, **arguments: Any) -> Any:
    """The tool's answer: its JSON, or its text when it answers none."""
    result = await _rpc(token, "tools/call", {"name": tool, "arguments": arguments})
    text = result["content"][0]["text"]
    assert result["isError"] is False, text
    return json.loads(text) if text[:1] in "{[" else text


async def _refused(token: str, tool: str, **arguments: Any) -> str:
    """The message of a call that fails."""
    result = await _rpc(token, "tools/call", {"name": tool, "arguments": arguments})
    message: str = result["content"][0]["text"]
    assert result["isError"] is True, message
    return message


async def _audited(db: AsyncSession, tool: str) -> str:
    """The newest audit row of `tool`, everything it keeps, as text."""
    db.expire_all()
    row = (
        await db.scalars(
            select(MCPToolCall)
            .where(MCPToolCall.tool_name == tool)
            .order_by(MCPToolCall.created_at.desc())
        )
    ).first()
    assert row is not None
    return json.dumps([row.arguments, row.error_message])


async def _checks(db: AsyncSession, count: int, **fields: Any) -> list[str]:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    checks = [make_check(agent_id=agent.id, **fields) for _ in range(count)]
    db.add_all(checks)
    await db.flush()
    return [str(check.id) for check in checks]


async def _add(db: AsyncSession, row: Any) -> str:
    db.add(row)
    await db.flush()
    return str(row.id)


def _email_config(**changes: Any) -> dict[str, Any]:
    return {
        "hostname": "smtp.gmail.com",
        "port": 587,
        "security": "starttls",
        "username": "alerts@example.test",
        "password": APP_PASSWORD,
        "from_email": "alerts@example.test",
        "to_email": "ops@example.test",
        **changes,
    }


class Mailbox:
    """What was handed to the SMTP library, in place of a server."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sent: list[tuple[Any, dict[str, Any]]] = []
        monkeypatch.setattr(aiosmtplib, "send", self._send)

    async def _send(self, message: Any, **settings: Any) -> None:
        self.sent.append((message, settings))


# ── The whole path ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("is_global", [True, False], ids=["later", "existing"])
async def test_gmail_alerts_are_set_up_and_read_back_over_mcp_alone(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, is_global: bool
) -> None:
    """A global alert watches a check created after it; one that exists is named."""
    mailbox = Mailbox(monkeypatch)
    token = await _token(db, "editor")
    (check_id,) = await _checks(db, 1)
    agent_id = (await _call(token, "get_check", check_id=check_id))["agent_id"]

    # 1. Discover what the Email type takes, and fill in every required field.
    types = await _call(token, "list_notification_provider_types")
    fields = next(t for t in types if t["type"] == "email")["config_schema"]
    config = _email_config()
    required = {name for name, field in fields.items() if field.get("required")}
    assert required <= set(config) <= set(fields)
    assert "starttls" in {option["value"] for option in fields["security"]["options"]}

    # 2. Create the provider, and 3. send it a test.
    provider = await _call(
        token,
        "create_notification_provider",
        provider_type="email",
        friendly_name="Gmail",
        config=config,
    )
    tested = await _call(
        token, "test_notification_provider", provider_id=provider["id"]
    )
    assert tested == {"success": True, "error": None}
    message, settings = mailbox.sent.pop()
    assert message["To"] == "ops@example.test"
    assert (settings["hostname"], settings["port"]) == ("smtp.gmail.com", 587)
    assert (settings["start_tls"], settings["password"]) == (True, APP_PASSWORD)

    # 4. An alert on status change that uses it.
    alert = await _call(
        token,
        "create_alert",
        name="Anything down",
        trigger_type="status_change",
        trigger_config=STATUS_CHANGE,
        is_global=is_global,
        check_ids=[] if is_global else [check_id],
        notification_provider_ids=[provider["id"]],
    )
    assert alert["notification_provider_ids"] == [provider["id"]]

    # A check goes down: its report queues it, and the two workers run.
    if is_global:
        later = await _call(
            token,
            "create_check",
            agent_id=agent_id,
            display_name="made-later",
            check_type="http",
            target="https://later.example.test",
        )
        check_id = later["id"]
    result = make_check_result(
        check_id=UUID(check_id), agent_id=UUID(agent_id), success=False, error="refused"
    )
    await _add(db, result)
    await AlertDecisionCoreService.queue_report_results(
        db, [(result.check_id, result.timestamp)]
    )
    assert await deliver_in(db) == 1
    assert "DOWN" in mailbox.sent.pop()[0]["Subject"]

    # 5. Read the log.
    log = await _call(token, "list_notification_logs", alert_id=alert["id"])
    (entry,) = log["items"]
    assert (entry["status"], entry["alert_name"]) == ("sent", "Anything down")
    assert (entry["provider_name"], entry["check_id"]) == ("Gmail", check_id)


# ── What a client reads before it calls ─────────────────────────────────────


OURS = {
    name
    for name in REGISTRY
    if name.endswith(("_alert", "_alerts", "_alert_providers", "_alert_checks"))
    or "notification" in name
}
SCHEMAS = {tool.name: tool.inputSchema for tool in ALL_TOOLS if tool.name in OURS}


@pytest.mark.parametrize("tool", sorted(SCHEMAS))
def test_an_input_schema_is_valid_and_its_references_resolve(tool: str) -> None:
    schema = SCHEMAS[tool]
    Draft202012Validator.check_schema(schema)

    def references(node: object) -> list[str]:
        if isinstance(node, dict):
            own = [node["$ref"]] if isinstance(node.get("$ref"), str) else []
            return own + [ref for value in node.values() for ref in references(value)]
        if isinstance(node, list):
            return [ref for item in node for ref in references(item)]
        return []

    for reference in references(schema):
        assert reference.startswith("#/$defs/")
        assert reference.removeprefix("#/$defs/") in schema["$defs"], reference


@pytest.mark.parametrize(
    ("trigger_type", "config"),
    [
        ("status_change", {"on_status": ["error"], "consecutive_failures": 3}),
        ("repeated_failure", {"consecutive_failures": 3}),
        ("threshold", {"metric": "latency_ms", "operator": ">", "value": 500}),
        ("ssl_cert_expiry", {"days_thresholds": [30, 7]}),
        ("no_data", {"missed_intervals": 3}),
        ("agent_offline", {"missed_intervals": 5}),
    ],
)
async def test_each_trigger_s_config_fits_the_schema_and_is_taken(
    db: AsyncSession, trigger_type: str, config: dict[str, Any]
) -> None:
    arguments = {
        "name": f"by {trigger_type}",
        "trigger_type": trigger_type,
        "trigger_config": config,
        "is_global": True,
    }
    schema = Draft202012Validator(SCHEMAS["create_alert"])
    assert schema.is_valid(arguments)
    assert not schema.is_valid({**arguments, "trigger_config": {"no_such": 1}})
    described = json.dumps(SCHEMAS["create_alert"]["$defs"])
    assert f"`{trigger_type}`" in described

    alert = await _call(await _token(db, "editor"), "create_alert", **arguments)

    assert alert["trigger_config"].items() >= config.items()


@pytest.mark.parametrize("tool", ["create_alert", "update_alert"])
def test_no_trigger_offers_a_filter_evaluation_does_not_read(tool: str) -> None:
    shapes = [d for d in SCHEMAS[tool]["$defs"].values() if "properties" in d]
    assert len(shapes) == 4
    assert [s for s in shapes if "check_filters" in s["properties"]] == []


def test_the_update_schemas_offer_only_what_a_change_may_hold() -> None:
    alert = SCHEMAS["update_alert"]["properties"]["changes"]["properties"]
    assert "is_global" not in alert
    assert "anyOf" in alert["trigger_config"]
    provider = SCHEMAS["update_notification_provider"]["properties"]["changes"]
    assert "whole" in provider["properties"]["config"]["description"]


def test_a_tool_that_destroys_something_says_so() -> None:
    marked = {
        tool.name
        for tool in ALL_TOOLS
        if tool.name in OURS and tool.annotations and tool.annotations.destructiveHint
    }
    assert marked == {
        "delete_alert",
        "delete_notification_provider",
        # A config sent replaces the stored one, secrets included.
        "update_notification_provider",
    }


# ── Who may call what ───────────────────────────────────────────────────────

READS = {
    "get_alert": "alerts:read",
    "list_alerts": "alerts:read",
    "get_notification_provider": "notifications:read",
    "list_notification_logs": "notifications:read",
    "list_notification_provider_types": "notifications:read",
    "list_notification_providers": "notifications:read",
}
WRITES = {
    "create_alert": "alerts:write",
    "delete_alert": "alerts:write",
    "disable_alert": "alerts:write",
    "enable_alert": "alerts:write",
    "set_alert_checks": "alerts:write",
    "set_alert_providers": "alerts:write",
    "update_alert": "alerts:write",
    "create_notification_provider": "notifications:write",
    "delete_notification_provider": "notifications:write",
    "disable_notification_provider": "notifications:write",
    "enable_notification_provider": "notifications:write",
    "test_notification_provider": "notifications:write",
    "update_notification_provider": "notifications:write",
}


def test_each_tool_takes_its_admin_route_s_scope_and_role() -> None:
    expected = {
        **{name: ((scope,), UserRole.VIEWER) for name, scope in READS.items()},
        **{name: ((scope,), UserRole.EDITOR) for name, scope in WRITES.items()},
    }
    assert {n: (REGISTRY[n].scopes, REGISTRY[n].role) for n in expected} == expected


@pytest.mark.parametrize(
    ("role", "scopes", "sees"),
    [
        ("viewer", ["*"], set(READS)),
        ("editor", ["*:read"], set(READS)),
        ("editor", ["*"], {*READS, *WRITES}),
        (
            "editor",
            ["alerts:*"],
            {n for n, s in {**READS, **WRITES}.items() if s.startswith("alerts")},
        ),
    ],
)
async def test_a_token_sees_the_tools_its_role_and_scopes_allow(
    db: AsyncSession, role: str, scopes: list[str], sees: set[str]
) -> None:
    listed = await _rpc(await _token(db, role, scopes), "tools/list", {})
    names = {tool["name"] for tool in listed["tools"]}
    assert names & {*READS, *WRITES} == sees


async def test_a_viewer_cannot_create_a_provider(db: AsyncSession) -> None:
    message = await _refused(
        await _token(db, "viewer"),
        "create_notification_provider",
        provider_type="email",
        friendly_name="nope",
        config=_email_config(),
    )
    assert "FORBIDDEN" in message
    assert await db.scalar(select(func.count(NotificationProvider.id))) == 0
    assert APP_PASSWORD not in await _audited(db, "create_notification_provider")


# ── Providers ───────────────────────────────────────────────────────────────


async def test_a_viewer_reads_a_provider_without_its_config(db: AsyncSession) -> None:
    provider_id = await _add(
        db, make_notification_provider(provider_type="email", config=_email_config())
    )
    viewer, editor = await _token(db, "viewer"), await _token(db, "editor")

    one = await _call(viewer, "get_notification_provider", provider_id=provider_id)
    page = await _call(viewer, "list_notification_providers", provider_type="email")
    whole = await _call(editor, "get_notification_provider", provider_id=provider_id)

    assert one["id"] == provider_id and one["config"] is None
    assert [item["config"] for item in page["items"]] == [None]
    assert APP_PASSWORD not in json.dumps([one, page])
    assert whole["config"]["password"] == APP_PASSWORD


async def test_providers_are_listed_by_type(db: AsyncSession) -> None:
    await _add(db, make_notification_provider())
    email = await _add(
        db, make_notification_provider(provider_type="email", config=_email_config())
    )
    token = await _token(db, "viewer")

    page = await _call(token, "list_notification_providers", provider_type="email")

    assert [item["id"] for item in page["items"]] == [email]
    bad = await _refused(token, "list_notification_providers", provider_type="pager")
    assert "homeassistant" in bad


async def test_a_provider_is_changed_switched_and_deleted(db: AsyncSession) -> None:
    provider_id = await _add(db, make_notification_provider(rate_limit_count=5))
    token = await _token(db, "editor")

    changed = await _call(
        token,
        "update_notification_provider",
        provider_id=provider_id,
        changes={"friendly_name": "renamed", "rate_limit_count": None},
    )
    assert (changed["friendly_name"], changed["rate_limit_count"]) == ("renamed", None)
    assert changed["config"] == {"post_url": "https://example.test/hook"}

    off = await _call(token, "disable_notification_provider", provider_id=provider_id)
    on = await _call(token, "enable_notification_provider", provider_id=provider_id)
    assert (off["is_enabled"], on["is_enabled"]) == (False, True)

    await _call(token, "delete_notification_provider", provider_id=provider_id)
    gone = await _refused(token, "get_notification_provider", provider_id=provider_id)
    assert "not found" in gone


async def test_a_refused_test_send_is_reported_without_what_was_sent(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(message: Any, **settings: Any) -> None:
        raise aiosmtplib.SMTPAuthenticationError(535, f"no: {settings['password']}")

    monkeypatch.setattr(aiosmtplib, "send", refuse)
    provider_id = await _add(
        db, make_notification_provider(provider_type="email", config=_email_config())
    )

    tested = await _call(
        await _token(db, "editor"),
        "test_notification_provider",
        provider_id=provider_id,
    )

    assert tested["success"] is False
    assert "535" in tested["error"] and APP_PASSWORD not in tested["error"]


async def test_a_test_send_that_never_answers_ends_before_the_transaction_does(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(message: Any, **settings: Any) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(aiosmtplib, "send", hang)
    # Under the 30 s after which the database ends an idle transaction.
    assert notification_core_service.TEST_SEND_TIMEOUT_SECONDS < 30
    monkeypatch.setattr(notification_core_service, "TEST_SEND_TIMEOUT_SECONDS", 0.05)
    provider_id = await _add(
        db, make_notification_provider(provider_type="email", config=_email_config())
    )

    tested = await _call(
        await _token(db, "editor"),
        "test_notification_provider",
        provider_id=provider_id,
    )

    assert tested["success"] is False and "TimeoutError" in tested["error"]


# ── No secret in the audit, nor in an error ─────────────────────────────────


def _marked_config(provider_type: str) -> tuple[dict[str, Any], dict[str, str]]:
    """A config with a mark of its own in every field its type declares."""
    provider = NotificationRegistry.get(provider_type)
    assert provider is not None
    marks = {
        name: f"mark{i}s3cret" for i, name in enumerate(provider.get_config_schema())
    }
    config: dict[str, Any] = dict(marks)
    for name in marks.keys() & URL_FIELDS:
        config[name] = f"https://hooks.example.test/{marks[name]}?k={marks[name]}"
    if "additional_headers" in marks:
        config["additional_headers"] = {"X-Route": marks["additional_headers"]}
    return config, marks


@pytest.mark.parametrize("provider_type", ["email", "webhook", "homeassistant"])
@pytest.mark.parametrize("nested", [False, True], ids=["create", "update"])
def test_only_fields_known_to_hold_no_secret_are_audited(
    provider_type: str, nested: bool
) -> None:
    config, marks = _marked_config(provider_type)
    arguments = {"changes": {"config": config}} if nested else {"config": config}

    kept = masked_arguments(arguments)
    read_back = masked_arguments(kept)

    shown = {name for name, mark in marks.items() if mark in json.dumps(kept)}
    assert shown == marks.keys() & SHOWN_FIELDS
    assert not shown & {"username", "password", "post_url", "additional_headers"}
    assert read_back == kept


def test_every_provider_type_is_held_to_it() -> None:
    assert set(NotificationRegistry.get_provider_types()) == {
        "email",
        "webhook",
        "homeassistant",
    }


@pytest.mark.parametrize(
    ("provider_type", "config", "secrets", "kept"),
    [
        (
            "email",
            _email_config(username="smtp-user-t0ken"),
            [APP_PASSWORD, "smtp-user-t0ken"],
            "smtp.gmail.com",
        ),
        (
            "webhook",
            {
                "post_url": "https://192.0.2.7/topic-s3cret",
                "additional_headers": {"X-Route": "hdr-s3cret"},
            },
            ["topic-s3cret", "hdr-s3cret"],
            "https://192.0.2.7",
        ),
        (
            "homeassistant",
            {"post_url": "https://192.0.2.7/ha/id-s3cret"},
            ["id-s3cret"],
            "https://192.0.2.7",
        ),
    ],
)
async def test_the_audit_of_a_create_and_an_update_keeps_no_secret(
    db: AsyncSession,
    provider_type: str,
    config: dict[str, Any],
    secrets: list[str],
    kept: str,
) -> None:
    token = await _token(db, "editor")
    created = await _call(
        token,
        "create_notification_provider",
        provider_type=provider_type,
        friendly_name="audited",
        config=config,
    )
    await _call(
        token,
        "update_notification_provider",
        provider_id=created["id"],
        changes={"config": config},
    )

    for tool in ("create_notification_provider", "update_notification_provider"):
        row = await _audited(db, tool)
        assert kept in row
        assert [secret for secret in secrets if secret in row] == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"config": '{"password": "pw-s3cret"}'},
        {"changes": '{"config": {"password": "pw-s3cret"}}'},
        {"config": {"passwrd": "pw-s3cret"}},
        {"config": {"to_email": {"nested": "pw-s3cret"}}},
        {"config": {"post_url": "pw-s3cret"}},
        {"config": {"post_url": "hooks.example.test/pw-s3cret"}},
        {"post_url": "https://192.0.2.7/pw-s3cret"},
        {"additional_headers": {"X-Route": "pw-s3cret"}},
        {"additional_headers": '{"X-Route": "pw-s3cret"}'},
    ],
    ids=str,
)
def test_a_malformed_call_s_secret_is_not_audited(arguments: dict[str, Any]) -> None:
    assert "pw-s3cret" not in json.dumps(masked_arguments(arguments))


@pytest.mark.parametrize("provider_type", ["webhook", "homeassistant"])
async def test_a_refused_url_is_not_quoted(
    db: AsyncSession, provider_type: str
) -> None:
    message = await _refused(
        await _token(db, "editor"),
        "create_notification_provider",
        provider_type=provider_type,
        friendly_name="no scheme",
        config={"post_url": "hooks.example.test/id-s3cret"},
    )

    assert "post_url must start with http:// or https://" in message
    assert "s3cret" not in message
    assert "s3cret" not in await _audited(db, "create_notification_provider")


# ── Alerts ──────────────────────────────────────────────────────────────────


async def test_an_alert_is_changed_switched_and_deleted(db: AsyncSession) -> None:
    alert_id = await _add(db, make_alert())
    token = await _token(db, "editor")

    changed = await _call(
        token,
        "update_alert",
        alert_id=alert_id,
        changes={"name": "renamed", "trigger_config": {"consecutive_failures": 4}},
    )
    assert changed["name"] == "renamed"
    assert changed["trigger_config"]["consecutive_failures"] == 4

    off = await _call(token, "disable_alert", alert_id=alert_id)
    on = await _call(token, "enable_alert", alert_id=alert_id)
    assert (off["is_enabled"], on["is_enabled"]) == (False, True)

    await _call(token, "delete_alert", alert_id=alert_id)
    assert "not found" in await _refused(token, "get_alert", alert_id=alert_id)


@pytest.mark.parametrize(
    ("tool", "id_name"),
    [("update_alert", "alert_id"), ("update_notification_provider", "provider_id")],
)
async def test_fields_sent_beside_the_id_are_refused_not_ignored(
    db: AsyncSession, tool: str, id_name: str
) -> None:
    message = await _refused(
        await _token(db, "editor"), tool, **{id_name: str(uuid4()), "is_enabled": False}
    )
    assert "changes is required" in message


async def test_an_alert_s_providers_and_checks_are_replaced_whole(
    db: AsyncSession,
) -> None:
    alert_id = await _add(db, make_alert())
    first = await _add(db, make_notification_provider())
    second = await _add(db, make_notification_provider())
    checks = await _checks(db, 2)
    token = await _token(db, "editor")

    added = await _call(
        token,
        "set_alert_providers",
        alert_id=alert_id,
        notification_provider_ids=[first],
    )
    swapped = await _call(
        token,
        "set_alert_providers",
        alert_id=alert_id,
        notification_provider_ids=[second],
    )
    watched = await _call(
        token, "set_alert_checks", alert_id=alert_id, check_ids=checks
    )

    assert added == {"added": 1, "removed": 0}
    assert swapped == {"added": 1, "removed": 1}
    assert watched == {"added": 2, "removed": 0}
    alert = await _call(token, "get_alert", alert_id=alert_id)
    assert alert["notification_provider_ids"] == [second]
    assert sorted(alert["check_ids"]) == sorted(checks)

    # A set left out is refused, never read as an empty one.
    missing = await _refused(token, "set_alert_checks", alert_id=alert_id)
    assert "check_ids" in missing
    unknown = str(uuid4())
    refused = await _refused(
        token,
        "set_alert_providers",
        alert_id=alert_id,
        notification_provider_ids=[unknown],
    )
    assert unknown in refused


@pytest.mark.parametrize("tool", ["create_alert", "set_alert_checks"])
async def test_a_synthetic_check_takes_an_admin_token_granting_checks_admin(
    db: AsyncSession, tool: str
) -> None:
    (synthetic,) = await _checks(
        db, 1, check_type="synthetic", script_code="async def run_check(page): ..."
    )
    if tool == "create_alert":
        arguments: dict[str, Any] = {
            "name": "browser",
            "trigger_type": "status_change",
            "trigger_config": STATUS_CHANGE,
        }
    else:
        arguments = {"alert_id": await _add(db, make_alert())}
    before = await db.scalar(select(func.count(Alert.id)))

    for role, scopes in (("editor", ["*"]), ("admin", ["*:read", "*:write"])):
        message = await _refused(
            await _token(db, role, scopes), tool, **arguments, check_ids=[synthetic]
        )
        assert "admin" in message
    assert await db.scalar(select(func.count(Alert.id))) == before

    await _call(await _token(db, "admin"), tool, **arguments, check_ids=[synthetic])


# ── The log ─────────────────────────────────────────────────────────────────


async def test_the_log_s_filters_are_held_to_the_route_s_bounds(
    db: AsyncSession,
) -> None:
    token = await _token(db, "viewer", ["notifications:read"])
    assert "retrying" in await _refused(token, "list_notification_logs", status="lost")
    assert "255" in await _refused(token, "list_notification_logs", search="x" * 256)
    assert "alert_id" in await _refused(token, "list_notification_logs", alert_id="1")
    empty = await _call(token, "list_notification_logs", status="failed")
    assert empty["items"] == []
