"""The MCP tools that delete, link, bulk-change, export and import checks.

Over the real MCP app, as test_mcp_wire.py drives it. Each tool that queues a
maintenance job has it run here by the job's own handler, so what is asserted is what
the checks became.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.background.maintenance_handlers import (
    bulk_check_create,
    bulk_check_delete,
    bulk_check_import,
    bulk_check_modify,
)
from app.mcp.authorization import REGISTRY
from app.mcp.server import MCP_MAX_BODY
from app.mcp.tools import ALL_TOOLS
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.models.maintenance_job_model import MaintenanceJob
from app.models.mcp_tool_call_model import MCPToolCall
from app.schemas.check_schema import CheckResponse
from app.schemas.import_export_schema import CheckExport
from app.services.core.mcp_audit_core_service import masked_arguments
from fixtures.factories import make_agent, make_alert, make_check
from mcp_server.test_mcp_wire import (
    SYNTHETIC_SCRIPT,
    _call,
    _headers,
    _payload,
    _result,
    _rpc,
    _token,
    wire_client,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET = "S3cretZZ9"
# An admin's "Read and write" token: every read and write, never `checks:admin`.
READ_WRITE = ["*:read", "*:write"]


async def _post(token: str, tool: str, arguments: dict[str, Any]) -> httpx.Response:
    async with wire_client() as client:
        return await client.post(
            "/mcp/", headers=_headers(token), json=_call(tool, arguments)
        )


async def _refusal(token: str, tool: str, arguments: dict[str, Any]) -> str:
    result = _result(await _post(token, tool, arguments))
    assert result["isError"] is True, result
    text: str = result["content"][0]["text"]
    return text


async def _agent(db: AsyncSession) -> Agent:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent


async def _checks(
    db: AsyncSession, agent_id: UUID, count: int, **fields: Any
) -> list[UUID]:
    checks = [make_check(agent_id=agent_id, **fields) for _ in range(count)]
    db.add_all(checks)
    await db.flush()
    return [check.id for check in checks]


async def _synthetic(db: AsyncSession, agent_id: UUID) -> UUID:
    (check_id,) = await _checks(
        db,
        agent_id,
        1,
        check_type="synthetic",
        target="https://app.test",
        script_code=SYNTHETIC_SCRIPT,
    )
    return check_id


async def _run(db: AsyncSession, handler: Any, job: dict[str, Any]) -> dict[str, Any]:
    """Run the queued job as its worker does; the progress it kept."""
    assert job["status"] == "queued"
    stored = await db.get(MaintenanceJob, UUID(job["id"]))
    assert stored is not None
    await handler.handle(db, stored)
    await db.flush()
    db.expire_all()
    progress = await db.scalar(
        select(MaintenanceJob.progress).where(MaintenanceJob.id == UUID(job["id"]))
    )
    assert progress is not None
    return dict(progress)


async def _on(db: AsyncSession, agent_id: UUID) -> list[Check]:
    db.expire_all()
    return list(
        (
            await db.scalars(
                select(Check)
                .where(Check.agent_id == agent_id)
                .order_by(Check.display_name)
            )
        ).all()
    )


async def _jobs(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count()).select_from(MaintenanceJob)) or 0)


async def _audited(db: AsyncSession, tool: str) -> MCPToolCall:
    db.expire_all()
    row = await db.scalar(select(MCPToolCall).where(MCPToolCall.tool_name == tool))
    assert row is not None
    return row


# ── The gate ────────────────────────────────────────────────────────────────


GATES = {
    "count_checks": (("checks:read",), UserRole.VIEWER),
    "delete_check": (("checks:write",), UserRole.EDITOR),
    "list_check_dependents": (("checks:read",), UserRole.VIEWER),
    "set_check_dependents": (("checks:write",), UserRole.EDITOR),
    "bulk_create_checks": (("checks:write",), UserRole.EDITOR),
    "bulk_enable_checks": (("checks:write",), UserRole.EDITOR),
    "bulk_disable_checks": (("checks:write",), UserRole.EDITOR),
    "bulk_update_checks": (("checks:write",), UserRole.EDITOR),
    "bulk_delete_checks": (("checks:write",), UserRole.EDITOR),
    "export_checks": (("checks:read",), UserRole.ADMIN),
    "import_checks": (("checks:admin",), UserRole.ADMIN),
}


def test_each_tool_needs_what_its_admin_route_needs() -> None:
    assert {
        name: (REGISTRY[name].scopes, REGISTRY[name].role) for name in GATES
    } == GATES


def test_the_tools_that_remove_or_overwrite_say_so() -> None:
    marked = {
        tool.name
        for tool in ALL_TOOLS
        if tool.annotations and tool.annotations.destructiveHint
    }
    assert marked & set(GATES) == {
        "delete_check",
        "bulk_delete_checks",
        "import_checks",
    }


async def test_a_read_write_admin_token_is_shown_export_but_not_import(
    db: AsyncSession,
) -> None:
    token = await _token(db, "admin", READ_WRITE)
    async with wire_client() as client:
        response = await client.post(
            "/mcp/", headers=_headers(token), json=_rpc("tools/list")
        )
    names = {tool["name"] for tool in _result(response)["tools"]}
    assert "export_checks" in names
    assert "import_checks" not in names


@pytest.mark.parametrize("tool", ["export_checks", "import_checks"])
async def test_an_editor_neither_exports_nor_imports(
    db: AsyncSession, tool: str
) -> None:
    token = await _token(db, "editor", ["*"])
    agent = await _agent(db)
    arguments: dict[str, Any] = {"agent_id": str(agent.id)}
    if tool == "import_checks":
        arguments["checks"] = [{"name": "a", "check_type": "ping", "target": "h"}]

    assert "requires the admin role" in await _refusal(token, tool, arguments)
    assert await _jobs(db) == 0


def test_no_tool_schema_holds_a_reference() -> None:
    """A `$ref` is read from the document's root, so one in a body nested under a
    property names nothing."""
    assert [
        tool.name for tool in ALL_TOOLS if '"$ref"' in json.dumps(tool.inputSchema)
    ] == []
    schema = next(t for t in ALL_TOOLS if t.name == "import_checks").inputSchema
    entry = schema["properties"]["checks"]["items"]
    assert "synthetic" in entry["properties"]["check_type"]["enum"]
    assert schema["required"] == ["agent_id", "checks"]


@pytest.mark.parametrize(
    "tool",
    [
        "update_agent",
        "update_alert",
        "update_check",
        "update_notification_provider",
        "update_status_page",
        "update_user",
    ],
)
async def test_an_update_that_leaves_out_changes_is_refused(
    db: AsyncSession, tool: str
) -> None:
    """Fields sent beside the id change nothing, so the caller is told, never
    answered as if they had; so is one that sent the id alone."""
    (id_name,) = [
        name
        for name in next(t for t in ALL_TOOLS if t.name == tool).inputSchema["required"]
        if name != "changes"
    ]
    token = await _token(db, "admin", ["*"])
    beside = await _refusal(token, tool, {id_name: str(uuid4()), "name": "x"})
    assert "Unknown argument: 'name'" in beside
    assert "changes (required)" in beside
    alone = await _refusal(token, tool, {id_name: str(uuid4())})
    assert "changes is required" in alone


# ── Delete and dependents ───────────────────────────────────────────────────


async def test_delete_check_deletes_it(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent = await _agent(db)
    agent_id = agent.id
    gone, kept = await _checks(db, agent_id, 2)

    response = await _post(token, "delete_check", {"check_id": str(gone)})

    assert _result(response)["isError"] is False
    assert [check.id for check in await _on(db, agent_id)] == [kept]


async def test_dependents_are_set_whole_and_listed(db: AsyncSession) -> None:
    editor = await _token(db, "editor", ["*"])
    viewer = await _token(db, "viewer", ["checks:read"])
    agent = await _agent(db)
    parent, first, second = await _checks(db, agent.id, 3)

    async def replace(*ids: UUID) -> Any:
        return _payload(
            await _post(
                editor,
                "set_check_dependents",
                {"check_id": str(parent), "dependent_ids": [str(i) for i in ids]},
            )
        )

    async def listed() -> list[str]:
        response = await _post(
            viewer, "list_check_dependents", {"check_id": str(parent)}
        )
        return [check["id"] for check in _payload(response)]

    assert await replace(first) == {"added": 1, "removed": 0}
    assert await listed() == [str(first)]
    assert await replace(second) == {"added": 1, "removed": 1}
    assert await listed() == [str(second)]

    # The route reads a body with no list as the empty set; the tool asks for it.
    refused = await _refusal(editor, "set_check_dependents", {"check_id": str(parent)})
    assert "dependent_ids is required" in refused
    assert await listed() == [str(second)]
    assert await replace() == {"added": 0, "removed": 1}


# ── A synthetic check is an admin's, whose token grants checks:admin ─────────


async def _write_synthetic(
    db: AsyncSession, tool: str
) -> tuple[UUID, UUID, dict[str, Any]]:
    """A synthetic check, a plain one, and arguments with which `tool` would change
    the synthetic one."""
    agent, other = await _agent(db), await _agent(db)
    synthetic = await _synthetic(db, agent.id)
    (plain,) = await _checks(db, agent.id, 1)
    both = {"check_ids": [str(synthetic), str(plain)]}
    arguments: dict[str, dict[str, Any]] = {
        "delete_check": {"check_id": str(synthetic)},
        "set_check_dependents": {
            "check_id": str(plain),
            "dependent_ids": [str(synthetic)],
        },
        "bulk_enable_checks": both,
        "bulk_disable_checks": both,
        "bulk_delete_checks": both,
        "bulk_update_checks": {**both, "agent_id": str(other.id)},
    }
    return synthetic, plain, arguments[tool]


SYNTHETIC_WRITES = [
    "delete_check",
    "set_check_dependents",
    "bulk_enable_checks",
    "bulk_disable_checks",
    "bulk_delete_checks",
    "bulk_update_checks",
]


@pytest.mark.parametrize("tool", SYNTHETIC_WRITES)
@pytest.mark.parametrize(
    ("role", "scopes"),
    [("editor", ["*"]), ("admin", READ_WRITE)],
    ids=["editor", "admin-read-write"],
)
async def test_a_synthetic_check_is_not_written_without_checks_admin(
    db: AsyncSession, tool: str, role: str, scopes: list[str]
) -> None:
    token = await _token(db, role, scopes)
    synthetic, plain, arguments = await _write_synthetic(db, tool)
    agent_id = await db.scalar(select(Check.agent_id).where(Check.id == synthetic))
    assert agent_id is not None

    assert "require admin privileges" in await _refusal(token, tool, arguments)

    after = {check.id: check for check in await _on(db, agent_id)}
    assert set(after) == {synthetic, plain}
    assert all(check.enabled for check in after.values())
    assert after[synthetic].depends_on_check_id is None
    assert await _jobs(db) == 0


@pytest.mark.parametrize("tool", SYNTHETIC_WRITES)
async def test_an_admin_granting_checks_admin_writes_a_synthetic_check(
    db: AsyncSession, tool: str
) -> None:
    token = await _token(db, "admin", ["*"])
    synthetic, _, arguments = await _write_synthetic(db, tool)

    payload_response = await _post(token, tool, arguments)
    assert _result(payload_response)["isError"] is False, payload_response.text

    handlers = {
        "bulk_delete_checks": bulk_check_delete,
        "bulk_update_checks": bulk_check_modify,
    }
    if tool in handlers:
        progress = await _run(db, handlers[tool], _payload(payload_response))
        assert (progress["success_count"], progress["failure_count"]) == (2, 0)
    if tool in {"delete_check", "bulk_delete_checks"}:
        assert await db.get(Check, synthetic) is None


async def test_a_bulk_create_makes_no_synthetic_check(db: AsyncSession) -> None:
    """Not even an admin's: a URL carries no script, and the job acts as no admin."""
    token = await _token(db, "admin", ["*"])
    agent_id = (await _agent(db)).id
    job = _payload(
        await _post(
            token,
            "bulk_create_checks",
            {
                "agent_id": str(agent_id),
                "items": [{"url": "synthetic://app.test"}, {"url": "https://a.test"}],
            },
        )
    )
    progress = await _run(db, bulk_check_create, job)
    assert (progress["success_count"], progress["failure_count"]) == (1, 1)
    assert [check.check_type for check in await _on(db, agent_id)] == ["http"]


# ── Bulk ────────────────────────────────────────────────────────────────────


async def test_bulk_enable_and_disable_apply_at_once(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = (await _agent(db)).id
    ids = {"check_ids": [str(i) for i in await _checks(db, agent_id, 3)]}

    for tool, enabled in (("bulk_disable_checks", False), ("bulk_enable_checks", True)):
        payload = _payload(await _post(token, tool, ids))
        assert payload == {"success_count": 3, "failure_count": 0, "errors": []}
        assert {check.enabled for check in await _on(db, agent_id)} == {enabled}


async def test_an_unknown_id_refuses_a_whole_bulk_call(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = (await _agent(db)).id
    (known,) = await _checks(db, agent_id, 1)
    missing = str(uuid4())

    refused = await _refusal(
        token, "bulk_disable_checks", {"check_ids": [str(known), missing]}
    )

    assert missing in refused
    assert [check.enabled for check in await _on(db, agent_id)] == [True]


async def test_bulk_update_and_delete_queue_a_job(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = (await _agent(db)).id
    ids = {"check_ids": [str(i) for i in await _checks(db, agent_id, 3)]}

    job = _payload(
        await _post(token, "bulk_update_checks", {**ids, "interval_seconds": 300})
    )
    await _run(db, bulk_check_modify, job)
    assert {check.interval_seconds for check in await _on(db, agent_id)} == {300}

    read = _payload(await _post(token, "get_maintenance_job", {"job_id": job["id"]}))
    assert read["progress"]["message"] == "Modified 3 of 3 check(s)"

    await _run(
        db, bulk_check_delete, _payload(await _post(token, "bulk_delete_checks", ids))
    )
    assert await _on(db, agent_id) == []


async def test_one_call_creates_110_checks(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = (await _agent(db)).id
    job = _payload(
        await _post(
            token,
            "bulk_create_checks",
            {
                "agent_id": str(agent_id),
                "items": [{"url": f"https://host-{n}.test"} for n in range(110)],
            },
        )
    )
    progress = await _run(db, bulk_check_create, job)
    assert (progress["success_count"], progress["failure_count"]) == (110, 0)
    assert len(await _on(db, agent_id)) == 110


async def test_a_bulk_create_with_alerts_needs_alerts_write(db: AsyncSession) -> None:
    alert = make_alert()
    db.add(alert)
    agent = await _agent(db)
    body = {"agent_id": str(agent.id), "items": [{"url": "https://a.test"}]}
    with_alert = {**body, "alert_ids": [str(alert.id)]}
    checks_only = await _token(db, "editor", ["checks:*"])
    both = await _token(db, "editor", ["checks:*", "alerts:write"])

    refused = await _refusal(checks_only, "bulk_create_checks", with_alert)
    assert refused.startswith("FORBIDDEN") and "alerts:write" in refused
    assert await _jobs(db) == 0
    row = await _audited(db, "bulk_create_checks")
    assert (row.success, row.denial_code) == (False, "scope_insufficient")

    # Without an alert the checks scope is enough; with both scopes, the alert is too.
    for token, arguments in ((checks_only, body), (both, with_alert)):
        response = await _post(token, "bulk_create_checks", arguments)
        assert _payload(response)["status"] == "queued"


async def test_bulk_update_assigns_an_alert_only_with_the_alerts_scope(
    db: AsyncSession,
) -> None:
    alert = make_alert()
    check = make_check(agent_id=(await _agent(db)).id)
    db.add_all([alert, check])
    await db.flush()
    body = {"check_ids": [str(check.id)], "alert_id": str(alert.id)}

    refused = await _refusal(
        await _token(db, "editor", ["checks:*"]), "bulk_update_checks", body
    )
    assert refused.startswith("FORBIDDEN") and "alerts:write" in refused
    assert await _jobs(db) == 0

    both = await _token(db, "editor", ["checks:*", "alerts:write"])
    response = await _post(both, "bulk_update_checks", body)
    assert _payload(response)["status"] == "queued"


# ── Export and import ───────────────────────────────────────────────────────


async def _export(token: str, agent_id: UUID) -> dict[str, Any]:
    response = await _post(token, "export_checks", {"agent_id": str(agent_id)})
    document: dict[str, Any] = _payload(response)
    return document


async def test_110_checks_are_copied_to_another_agent(db: AsyncSession) -> None:
    """Export's `checks` go into import as they came, every setting and link kept."""
    token = await _token(db, "admin", ["*"])
    source, target = (await _agent(db)).id, (await _agent(db)).id
    parent = make_check(agent_id=source, display_name="gateway")
    db.add(parent)
    await db.flush()
    db.add_all(
        [
            make_check(
                agent_id=source,
                display_name="db",
                check_type="postgres",
                target="db.test",
                check_config={
                    "connection_string": f"postgresql://m:{SECRET}@db.test:5432/app",
                    "query": "SELECT 1",
                },
                tags=["storage"],
            ),
            make_check(
                agent_id=source,
                display_name="browser",
                check_type="synthetic",
                target="https://app.test",
                script_code=SYNTHETIC_SCRIPT,
            ),
            *(
                make_check(
                    agent_id=source,
                    display_name=f"web-{n:03}",
                    check_type="http",
                    target=f"https://web-{n:03}.test/health",
                    check_config={"expected_status": 204},
                    enabled=n % 2 == 0,
                    depends_on_check_id=parent.id,
                )
                for n in range(107)
            ),
        ]
    )
    await db.flush()

    exported = await _export(token, source)
    assert exported["total_checks"] == 110
    job = _payload(
        await _post(
            token,
            "import_checks",
            {"agent_id": str(target), "checks": exported["checks"]},
        )
    )
    assert SECRET not in json.dumps(job)
    progress = await _run(db, bulk_check_import, job)

    assert (progress["created"], progress["errors"]) == (110, [])
    copied = await _export(token, target)

    def by_name(document: dict[str, Any]) -> dict[str, Any]:
        return {check["name"]: check for check in document["checks"]}

    assert by_name(copied) == by_name(exported)


async def test_an_import_replaces_only_when_asked(db: AsyncSession) -> None:
    token = await _token(db, "admin", ["*"])
    agent_id = (await _agent(db)).id
    await _checks(db, agent_id, 1, display_name="web", target="old.test")
    entry = {"name": "web", "check_type": "ping", "target": "new.test"}

    for mode, target in (("merge", "old.test"), ("replace", "new.test")):
        job = _payload(
            await _post(
                token,
                "import_checks",
                {"agent_id": str(agent_id), "mode": mode, "checks": [entry]},
            )
        )
        await _run(db, bulk_check_import, job)
        assert [check.target for check in await _on(db, agent_id)] == [target]


async def test_a_bad_entry_is_named_and_queues_nothing(db: AsyncSession) -> None:
    token = await _token(db, "admin", ["*"])
    agent_id = (await _agent(db)).id
    checks = [
        {"name": "ok", "check_type": "ping", "target": "h"},
        {"name": "bad", "check_type": "gopher", "target": SECRET},
    ]
    refused = await _refusal(
        token, "import_checks", {"agent_id": str(agent_id), "checks": checks}
    )
    assert "checks.1.check_type" in refused
    assert SECRET not in refused
    assert await _jobs(db) == 0


# ── The size of a call ──────────────────────────────────────────────────────


async def test_the_sizes_the_descriptions_give_are_true(db: AsyncSession) -> None:
    """1,800 checks as exported, and 10,000 URLs or ids, fit in one body."""
    token = await _token(db, "admin", ["*"])
    agent_id = (await _agent(db)).id
    await _checks(
        db,
        agent_id,
        1,
        display_name="storage-server-01 https",
        check_type="http",
        target="https://storage-server-01.example.test/health",
        tags=["storage", "production"],
    )
    response = await _post(token, "export_checks", {"agent_id": str(agent_id)})
    (entry,) = _payload(response)["checks"]
    shown = len(_result(response)["content"][0]["text"])
    assert 300 < shown < 800

    item = {
        "url": "https://web-server-01.example.test/health",
        "display_name": "web-server-01 api",
    }
    for tool, arguments in (
        ("import_checks", {"agent_id": str(agent_id), "checks": [entry] * 1800}),
        ("bulk_create_checks", {"agent_id": str(agent_id), "items": [item] * 10_000}),
        ("bulk_delete_checks", {"check_ids": [str(uuid4())] * 10_000}),
    ):
        body = json.dumps(_call(tool, arguments), separators=(",", ":"))
        assert len(body) <= MCP_MAX_BODY, (tool, len(body))


async def test_a_call_past_the_limit_is_told_to_split(db: AsyncSession) -> None:
    token = await _token(db, "admin", ["*"])
    entry = {"name": "a" * 1000, "check_type": "ping", "target": "h"}
    response = await _post(
        token,
        "import_checks",
        {"agent_id": str(uuid4()), "checks": [entry] * 1100},
    )
    assert response.status_code == 413
    assert "send fewer items in each call" in response.json()["error"]


# ── What the audit keeps ────────────────────────────────────────────────────


SECRET_FORMS: list[dict[str, Any]] = [
    {"target": f"https://u:{SECRET}@a.test/x"},
    {"target": f"https://u:a/{SECRET}@a.test/x"},
    {"target": f"https://a.test/x?token={SECRET}"},
    {"connection_string": f"postgresql://m:{SECRET}@db.test/app"},
    {"connection_string": f"postgresql://m:a/{SECRET}@db.test/app"},
    {"connection_string": f"postgresql://m:a#{SECRET}@db.test/app"},
    {"connection_string": f"postgresql://db.test/app?opaque={SECRET}"},
    {"connection_string": f"host=db.test user=m password='a {SECRET}'"},
    {"nameserver": f"https://u:a?{SECRET}@dns.test/dns-query"},
    {"query": f"SELECT 1 WHERE api_key = '{SECRET}'"},
    {"description": f"login password={SECRET}"},
    {"script_code": f"page.fill('#pw', '{SECRET}')"},
    {"headers": {"Authorization": f"Bearer {SECRET}"}},
    {"password": SECRET},
]


@pytest.mark.parametrize("fields", SECRET_FORMS, ids=[str(i) for i in range(14)])
@pytest.mark.parametrize("encoded", [False, True], ids=["list", "json-text"])
def test_an_import_entry_s_secret_is_not_kept(
    fields: dict[str, Any], encoded: bool
) -> None:
    checks: Any = [{"name": "db-main", "check_type": "http", **fields}]
    stored = masked_arguments(
        {"agent_id": "a", "checks": json.dumps(checks) if encoded else checks}
    )
    assert SECRET not in json.dumps(stored)
    assert "db-main" in json.dumps(stored), "the audit still says what was sent"
    # Read back, a row is masked again and must come out as it went in.
    assert masked_arguments(stored) == stored


def test_text_that_only_looks_like_json_is_kept_by_its_size() -> None:
    broken = f'[{{"name": "a", "script_code": "fill(\'{SECRET}\')"'
    assert masked_arguments({"checks": broken}) == {
        "checks": f"<{len(broken)} characters>"
    }
    assert masked_arguments({"note": "[ERROR] disk"}) == {"note": "[ERROR] disk"}


async def test_an_import_s_and_a_bulk_create_s_secrets_stay_out_of_the_audit(
    db: AsyncSession,
) -> None:
    token = await _token(db, "admin", ["*"])
    agent_id = str((await _agent(db)).id)
    entry = {
        "name": "db-main",
        "check_type": "postgres",
        "target": f"https://u:{SECRET}@a.test",
        "connection_string": f"postgresql://m:a/{SECRET}@db.test/app",
        "query": "SELECT 1",
    }
    calls: dict[str, dict[str, Any]] = {
        "import_checks": {"agent_id": agent_id, "checks": [entry]},
        "bulk_create_checks": {
            "agent_id": agent_id,
            "items": [{"url": f"https://u:{SECRET}@a.test", "display_name": "db-main"}],
        },
    }
    for tool, arguments in calls.items():
        assert _payload(await _post(token, tool, arguments))["status"] == "queued"
        row = await _audited(db, tool)
        kept = json.dumps(row.arguments)
        assert row.success is True
        assert "db-main" in kept
        assert SECRET not in kept


# ── Less to read ────────────────────────────────────────────────────────────


async def test_fields_cut_a_check_wherever_one_is_returned(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = (await _agent(db)).id
    first, second = await _checks(db, agent_id, 2, tags=["a"])
    wanted = {"fields": ["tags"]}
    one = {"check_id": str(first), **wanted}

    page = _payload(await _post(token, "list_checks", wanted))
    assert page["total"] == 2
    assert sorted(page["items"], key=lambda c: c["id"]) == sorted(
        ({"id": str(i), "tags": ["a"]} for i in (first, second)), key=lambda c: c["id"]
    )

    for tool, arguments in (
        ("get_check", one),
        ("enable_check", one),
        ("disable_check", one),
        ("update_check", {**one, "changes": {"interval_seconds": 90}}),
    ):
        assert _payload(await _post(token, tool, arguments)) == {
            "id": str(first),
            "tags": ["a"],
        }, tool
    made = {
        "agent_id": str(agent_id),
        "display_name": "made",
        "check_type": "ping",
        "target": "h",
        **wanted,
    }
    assert set(_payload(await _post(token, "create_check", made))) == {"id", "tags"}
    cloned = {
        "check_id": str(first),
        "changes": {"display_name": "clone"},
        **wanted,
    }
    assert set(_payload(await _post(token, "clone_check", cloned))) == {"id", "tags"}

    await _post(
        token,
        "set_check_dependents",
        {"check_id": str(first), "dependent_ids": [str(second)]},
    )
    assert _payload(await _post(token, "list_check_dependents", one)) == [
        {"id": str(second), "tags": ["a"]}
    ]


async def test_a_check_is_whole_unless_fields_are_named(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    (check_id,) = await _checks(db, (await _agent(db)).id, 1)
    one = {"check_id": str(check_id)}

    for tool in ("get_check", "enable_check"):
        assert set(_payload(await _post(token, tool, one))) == set(
            CheckResponse.model_fields
        )

    refused = await _refusal(token, "disable_check", {**one, "fields": ["nmae"]})
    assert "Unknown fields: nmae" in refused and "display_name" in refused
    # Refused before anything is changed.
    assert _payload(await _post(token, "get_check", one))["enabled"] is True


async def test_an_export_without_nulls_imports_as_the_whole_one(
    db: AsyncSession,
) -> None:
    """Over a check that has settings of its own: a null clears each, so the nulls of
    what the check could have stay."""
    token = await _token(db, "admin", ["*"])
    source = (await _agent(db)).id
    await _checks(
        db, source, 1, display_name="web", target="new.test", check_type="http"
    )
    exports = {
        nulls: _payload(
            await _post(
                token,
                "export_checks",
                {"agent_id": str(source), "include_nulls": nulls},
            )
        )["checks"]
        for nulls in (False, True)
    }
    assert set(exports[True][0]) == set(CheckExport.model_fields)
    nulls_kept = {k for k, v in exports[False][0].items() if v is None}
    assert nulls_kept == {
        "depends_on",
        "tags",
        "description",
        "resend_notification_after",
        "latency_warn_ms",
        "latency_fail_ms",
        "expected_status",
        "accepted_statuses",
        "assertions",
        "http_method",
        "verify_ssl",
        "headers",
        "body",
        "connect_to",
    }
    assert len(json.dumps(exports[False])) < len(json.dumps(exports[True])) * 0.75

    results = []
    for checks in exports.values():
        target = (await _agent(db)).id
        (parent,) = await _checks(db, target, 1, display_name="parent")
        await _checks(
            db,
            target,
            1,
            display_name="web",
            check_type="http",
            depends_on_check_id=parent,
            tags=["x"],
            resend_notification_after=3,
            check_config={"expected_status": 500, "verify_ssl": False},
        )
        job = _payload(
            await _post(
                token,
                "import_checks",
                {"agent_id": str(target), "mode": "replace", "checks": checks},
            )
        )
        await _run(db, bulk_check_import, job)
        (web,) = [c for c in await _on(db, target) if c.display_name == "web"]
        results.append(
            (
                web.target,
                web.depends_on_check_id,
                web.tags,
                web.resend_notification_after,
                web.check_config,
            )
        )
    assert results[0] == results[1] == ("new.test", None, None, None, {})


# ── Tags and counts ─────────────────────────────────────────────────────────


async def test_one_call_tags_many_checks_and_one_counts_them(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = (await _agent(db)).id
    ids = await _checks(db, agent_id, 110, tags=["prod", "old"])
    await _checks(db, agent_id, 1)

    job = _payload(
        await _post(
            token,
            "bulk_update_checks",
            {
                "check_ids": [str(i) for i in ids],
                "add_tags": ["fn-network"],
                "remove_tags": ["old"],
            },
        )
    )
    await _run(db, bulk_check_modify, job)

    assert _payload(await _post(token, "count_checks", {})) == {
        "total": 111,
        "tags": [{"tag": "fn-network", "count": 110}, {"tag": "prod", "count": 110}],
    }
    assert _payload(await _post(token, "count_checks", {"tag": "none"}))["total"] == 0

    changes = {"add_tags": ["edge"], "remove_tags": ["prod"]}
    updated = await _post(
        token,
        "update_check",
        {"check_id": str(ids[0]), "changes": changes, "fields": ["tags"]},
    )
    assert _payload(updated)["tags"] == ["fn-network", "edge"]
