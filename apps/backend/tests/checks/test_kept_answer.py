"""A failed http or json check keeps the start of its answer when an editor switched it
on: stored for no other check, whatever an agent sends, and read by editors and admins,
never viewers."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.schemas.check_result_schema import AgentReportRequest
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from checks import test_accepted_statuses as base
from checks.test_check_forms_save_what_they_show import _saved, _signed_in
from fixtures.envelope import api_body
from fixtures.factories import make_check, make_check_result
from httpx import AsyncClient
from mcp_server.test_mcp_wire import _call, _headers, _payload, _token, wire_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new = base.api, base.new
CHECKS, URL = base.CHECKS, base.URL
ANSWER = "Access denied for jane@example.test"
ON = {"keep_failed_answer": True}


async def _reported(
    db: AsyncSession, agent: Agent, check: Check, *, success: bool, answer: str
) -> str | None:
    """What is stored of `answer`, sent with a result."""
    report = AgentReportRequest(
        agent_id=agent.id,
        timestamp=utc_now(),
        checks=[
            {
                "timestamp": utc_now().isoformat(),
                "check_id": str(check.id),
                "display_name": check.display_name,
                "check_type": check.check_type,
                "target": check.target,
                "success": success,
                "error": None if success else "no",
                "response_data": answer,
            }
        ],
    )
    done = await CheckResultCoreService.process_agent_report(
        db, report, verified_key_hash=agent.api_key_hash
    )
    assert done is not None
    stored = await db.execute(
        select(CheckResult.response_data)
        .where(CheckResult.check_id == check.id)
        .order_by(CheckResult.timestamp.desc())
        .limit(1)
    )
    return stored.scalar_one()


@pytest.mark.parametrize(
    ("check_type", "config", "success", "kept"),
    [
        ("http", ON, False, True),
        ("json", ON, False, True),
        ("http", ON, True, False),
        ("http", {}, False, False),
        ("http", {"keep_failed_answer": False}, False, False),
        ("http", {"keep_failed_answer": "true"}, False, False),
        # Left behind by a release that did not know it, when the type changed.
        ("tcp", ON, False, False),
    ],
)
async def test_an_answer_is_stored_only_for_a_failed_check_set_to_keep_it(
    db: AsyncSession,
    new: Agent,
    check_type: str,
    config: dict[str, Any],
    success: bool,
    kept: bool,
) -> None:
    """An agent that has not heard it was switched off still sends one."""
    check = make_check(
        agent_id=new.id,
        display_name="c",
        check_type=check_type,
        target=URL,
        check_config=dict(config),
    )
    db.add(check)
    await db.flush()

    stored = await _reported(db, new, check, success=success, answer="x" * 9000)

    assert stored == ("x" * 4096 if kept else None)


async def test_it_is_off_until_an_editor_switches_it_on(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    made = api_body(await base._create(api, new))
    assert made["keep_failed_answer"] is False
    changed = await api.patch(f"{CHECKS}/{made['id']}", json=ON)
    assert api_body(changed)["keep_failed_answer"] is True
    ping = {"display_name": "p", "check_type": "ping", "target": "192.0.2.10"}
    pinged = api_body(await base._create(api, new, **ping))
    assert pinged["keep_failed_answer"] is None
    assert (await api.delete(f"{CHECKS}/{pinged['id']}")).status_code in (200, 204)
    cloned = await api.post(
        f"{CHECKS}/{made['id']}/clone", json={"display_name": "clone"}
    )
    assert api_body(cloned)["keep_failed_answer"] is True

    document = await CheckTransferCoreService.export_document(db, new.id)
    entries = [e.model_dump(mode="json") for e in document.checks]
    assert [e["keep_failed_answer"] for e in entries] == [True, True]
    third = await base._agent(db, "third", new=True)
    await CheckTransferCoreService.bulk_import_checks(
        db, third.id, entries, overwrite=False, actor_is_admin=True
    )
    imported = await CheckCoreService.list_checks_for_agent(db, third.id)
    assert [c.keep_failed_answer for c in imported] == [True, True]

    off = await api.patch(f"{CHECKS}/{made['id']}", json={"keep_failed_answer": False})
    assert api_body(off)["keep_failed_answer"] is False


@pytest.mark.parametrize("action", ["update", "clone"])
async def test_the_form_switches_it(db: AsyncSession, new: Agent, action: str) -> None:
    check = await base._stored(db, new)
    async with await _signed_in(db, "editor") as web:
        untouched = await _saved(db, web, check, "update")
        assert not untouched.keep_failed_answer
        check.check_config = dict(ON)
        await db.flush()
        kept = await _saved(db, web, check, action)
        assert kept.keep_failed_answer is True
    async with await _signed_in(db, "editor") as web:
        off = await _saved(db, web, check, "update", None, keep_failed_answer=None)
    assert not off.keep_failed_answer


async def _failed(db: AsyncSession, agent: Agent) -> tuple[Check, CheckResult]:
    check = await base._stored(db, agent, **ON)
    result = make_check_result(
        check_id=check.id,
        agent_id=agent.id,
        success=False,
        error='Assertion 1: the body does not contain "Welcome"',
        error_kind="content_mismatch",
        response_data=ANSWER,
        timestamp=utc_now() - timedelta(minutes=1),
    )
    db.add(result)
    await db.flush()
    return check, result


@pytest.mark.parametrize(
    ("role", "reads"), [("viewer", False), ("editor", True), ("admin", True)]
)
async def test_who_reads_the_answer(
    db: AsyncSession, new: Agent, role: str, reads: bool
) -> None:
    check, result = await _failed(db, new)

    async with await _signed_in(db, role) as web:
        panel = await web.get(f"/check/{check.id}")
        status = await web.get("/status")
    assert panel.status_code == 200
    assert ("jane@example.test" in panel.text) is reads
    assert ("Last Failed Answer" in panel.text) is reads
    assert "jane@example.test" not in status.text

    token = await _token(db, role, ["*"])

    async def read(tool: str, **arguments: str) -> Any:
        async with wire_client() as client:
            return await client.post(
                "/mcp/",
                headers=_headers(token),
                json=_call(tool, {"check_id": str(check.id), **arguments}),
            )

    one = _payload(await read("get_check_result", result_id=str(result.id)))
    assert one["response_data"] == (ANSWER if reads else None)
    for tool in ("get_check_results", "get_check_history", "get_check_summary"):
        assert "jane@example.test" not in (await read(tool)).text
    # A viewer reads the failure by its kind, never what the page held.
    assert (
        one["error"] == "Response did not match what the check expects"
    ) is not reads


async def test_an_answer_is_drawn_as_text(db: AsyncSession, new: Agent) -> None:
    """In a box that scrolls, so the keyboard can reach it."""
    check, result = await _failed(db, new)
    result.response_data = "<script>alert(1)</script>"
    await db.flush()

    async with await _signed_in(db, "editor") as web:
        panel = await web.get(f"/check/{check.id}")

    assert "<script>alert(1)" not in panel.text
    assert "&lt;script&gt;alert(1)" in panel.text
    assert (
        '<pre tabindex="0" role="region" aria-label="Last failed answer"' in panel.text
    )
