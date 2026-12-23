"""`null` for any field a change takes is applied or refused by name, never a failure.

A field whose column takes no null is refused, on every resource a change can reach.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from app.core import rate_limit
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.base_model import Base
from app.models.check_model import Check
from app.models.notification_provider_model import NotificationProvider
from app.models.status_page_model import StatusPage
from app.models.user_model import User
from app.schemas.admin_agent_schema import AdminAgentUpdate
from app.schemas.admin_alert_schema import AdminAlertUpdate
from app.schemas.admin_check_schema import (
    AdminBulkModify,
    AdminCheckClone,
    AdminCheckUpdate,
)
from app.schemas.admin_notification_schema import AdminProviderUpdate
from app.schemas.admin_status_page_schema import AdminStatusPageUpdate
from app.schemas.admin_user_schema import AdminUserUpdate
from fixtures.factories import (
    make_agent,
    make_alert,
    make_check,
    make_notification_provider,
    make_user,
)
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from pydantic import BaseModel, ValidationError
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# Each changeable resource: what a change to it holds, and the table it is written to.
CHANGES: list[tuple[type[BaseModel], type[Base]]] = [
    (AdminCheckUpdate, Check),
    (AdminCheckClone, Check),
    (AdminBulkModify, Check),
    (AdminAgentUpdate, Agent),
    (AdminAlertUpdate, Alert),
    (AdminProviderUpdate, NotificationProvider),
    (AdminStatusPageUpdate, StatusPage),
    (AdminUserUpdate, User),
]
# A clone's agent, sent as null, is its source's.
MEANS_UNCHANGED = {(AdminCheckClone, "agent_id")}


def _required_fields() -> list[tuple[type[BaseModel], str]]:
    return [
        (schema, name)
        for schema, model in CHANGES
        for name in schema.model_fields
        if (column := inspect(model).columns.get(name)) is not None
        and not column.nullable
        and (schema, name) not in MEANS_UNCHANGED
    ]


@pytest.mark.parametrize(
    ("schema", "field"),
    _required_fields(),
    ids=lambda value: value if isinstance(value, str) else value.__name__,
)
def test_a_field_whose_column_takes_no_null_is_refused(
    schema: type[BaseModel], field: str
) -> None:
    sent: dict[str, Any] = {field: None}
    if schema is AdminBulkModify:
        sent["check_ids"] = [uuid4()]
    with pytest.raises(ValidationError) as refused:
        schema.model_validate(sent)
    assert field in str(refused.value)


BROKEN = "the tool failed"
CHECKS: dict[str, dict[str, Any]] = {
    "ping": {"target": "192.0.2.1"},
    "tcp": {"target": "192.0.2.1:80"},
    "http": {
        "target": "http://192.0.2.1/",
        "check_config": {"expected_status": 200, "verify_ssl": True},
    },
    "json": {
        "target": "http://192.0.2.1/",
        "check_config": {"json_path": "a", "expected_value": "1"},
    },
    "dns": {"target": "192.0.2.1", "check_config": {"record_type": "A"}},
    "postgres": {
        "target": "postgresql://u:p@192.0.2.1/db",
        "check_config": {"connection_string": "postgresql://u:p@192.0.2.1/db"},
    },
}


async def _sweep(
    mcp: McpCaller, tool: str, ids: dict[str, str], fields: Any, reread: str | None
) -> list[str]:
    broken = []
    for field in fields:
        rate_limit.mcp_token_calls.reset()
        _, text = await mcp.call(tool, **ids, changes={field: None})
        if BROKEN in text:
            broken.append(f"{tool}({field}=null)")
        if reread:
            failed, text = await mcp.call(reread, **ids)
            if failed:
                broken.append(f"{reread} after {field}=null: {text}")
    return broken


@pytest.mark.parametrize("check_type", CHECKS)
async def test_null_in_a_check_change_or_clone(
    db: AsyncSession, check_type: str
) -> None:
    _, token = await user_with_token(db, "admin", ["*:*"])
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type=check_type, **CHECKS[check_type])
    db.add(check)
    await db.flush()
    ids = {"check_id": str(check.id)}
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        assert (await mcp.ok("get_check", **ids))["check_type"] == check_type
        broken = await _sweep(
            mcp, "update_check", ids, AdminCheckUpdate.model_fields, "get_check"
        )
        for field in AdminCheckClone.model_fields:
            rate_limit.mcp_token_calls.reset()
            changes = {"display_name": f"c-{uuid4().hex[:8]}", field: None}
            _, text = await mcp.call("clone_check", **ids, changes=changes)
            if BROKEN in text:
                broken.append(f"clone_check({field}=null)")
        # A retype alone, with nothing the new type needs.
        for new_type in CHECKS:
            rate_limit.mcp_token_calls.reset()
            changes = {"display_name": f"c-{uuid4().hex[:8]}", "check_type": new_type}
            _, text = await mcp.call("clone_check", **ids, changes=changes)
            if BROKEN in text:
                broken.append(f"clone_check(check_type={new_type})")
    assert broken == []


async def test_null_in_every_other_change(db: AsyncSession) -> None:
    _, token = await user_with_token(db, "admin", ["*:*"])
    agent, alert = make_agent(), make_alert()
    provider, other = make_notification_provider(), make_user(role="viewer")
    db.add_all([agent, alert, provider, other])
    await db.flush()
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        page = await mcp.ok("create_status_page", name="Ops", slug="ops")
        broken = []
        for tool, ids, schema, reread in (
            ("update_agent", {"agent_id": agent.id}, AdminAgentUpdate, "get_agent"),
            ("update_alert", {"alert_id": alert.id}, AdminAlertUpdate, "get_alert"),
            (
                "update_notification_provider",
                {"provider_id": provider.id},
                AdminProviderUpdate,
                "get_notification_provider",
            ),
            ("update_user", {"user_id": other.id}, AdminUserUpdate, "get_user"),
            (
                "update_status_page",
                {"status_page_id": page["id"]},
                AdminStatusPageUpdate,
                "get_status_page",
            ),
        ):
            texts = {key: str(value) for key, value in ids.items()}
            broken += await _sweep(mcp, tool, texts, schema.model_fields, reread)
    assert broken == []
