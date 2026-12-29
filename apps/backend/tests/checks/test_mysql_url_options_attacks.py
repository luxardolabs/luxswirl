"""What an earlier release stored in a MySQL check's URL is edited by every path, and
what a new one is refused for is said by every path, quoting nothing of the URL."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from app.background.maintenance_handlers import bulk_check_create
from app.background.maintenance_worker import JobFailed
from app.core.exceptions import ValidationException
from app.models.enum_model import MaintenanceJobKind
from app.models.maintenance_job_model import MaintenanceJob
from app.models.mcp_tool_call_model import MCPToolCall
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.shared.credential_mask import mask_credentials
from app.shared.log_redaction import scrub_text
from app.shared.mysql_url import INVALID_SSL, SSL_TWICE, UNREAD_OPTION
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_agent, make_check, make_user
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET = "S3cretZZ9"
URL = f"mysql://monitor:{SECRET}@192.0.2.10:3306/db"
BAD = f"{URL}?ssl-mode=REQUIRED"
LEGACY: dict[str, tuple[str, dict[str, Any]]] = {
    "target": (BAD, {}),
    "conn": ("192.0.2.10", {"connection_string": BAD}),
    "both": (BAD, {"connection_string": BAD}),
    "amp-quote": (f"{URL}?a=1&b='x\"&amp;=<2>", {}),
    "fragment": (f"{URL}#ssl=true", {}),
    "blank-ssl": (f"{URL}?ssl", {}),
    "pw-with-?": (f"mysql://monitor:ab?{SECRET}@192.0.2.10/db", {}),
    "control-good": (f"{URL}?ssl=true", {}),
}


async def _legacy(db: AsyncSession, key: str) -> Any:
    target, config = LEGACY[key]
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        display_name="c",
        check_type="mysql",
        target=target,
        check_config=config,
    )
    db.add(check)
    await db.flush()
    return check


@pytest.mark.parametrize("key", LEGACY)
async def test_web_form_saved_untouched(db: AsyncSession, key: str) -> None:
    check = await _legacy(db, key)
    async with await forms._signed_in(db, "editor") as web:
        saved = await forms._saved(db, web, check, "update", None, description="kept")
    assert saved.description == "kept"
    assert saved.target == LEGACY[key][0]


@pytest.mark.parametrize("key", LEGACY)
async def test_api_and_mcp_round_trip(db: AsyncSession, key: str) -> None:
    check = await _legacy(db, key)
    cid = str(check.id)
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        got = await mcp.call("get_check", {"check_id": cid})
        await mcp.call(
            "update_check",
            {
                "check_id": cid,
                "changes": {
                    "target": got["target"],
                    "connection_string": got["connection_string"],
                    "description": "kept",
                },
            },
        )
    await db.refresh(check)
    assert check.description == "kept"


@pytest.mark.parametrize("key", LEGACY)
async def test_replace_import_round_trip(db: AsyncSession, key: str) -> None:
    check = await _legacy(db, key)
    doc = await CheckTransferCoreService.export_document(db, check.agent_id)
    entry = doc.model_dump(mode="json")["checks"][0]
    entry["description"] = "kept"
    out = await CheckTransferCoreService.bulk_import_checks(
        db, check.agent_id, [entry], overwrite=True, actor_is_admin=True
    )
    assert out["errors"] == []


@pytest.mark.parametrize("key", LEGACY)
async def test_enable_disable_and_bulk_modify(db: AsyncSession, key: str) -> None:
    check = await _legacy(db, key)
    out = await CheckCoreService.bulk_modify(
        db, [check.id], CheckUpdate(interval_seconds=77), actor_is_admin=False
    )
    assert out["errors"] == []
    for enabled in (False, True):
        await CheckCoreService.update_check(db, check.id, CheckUpdate(enabled=enabled))


async def test_new_import_entry_is_refused_unquoted(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    check = await _legacy(db, "target")
    doc = await CheckTransferCoreService.export_document(db, check.agent_id)
    entry = doc.model_dump(mode="json")["checks"][0] | {"name": "other"}
    with caplog.at_level(logging.DEBUG):
        out = await CheckTransferCoreService.bulk_import_checks(
            db, check.agent_id, [entry], overwrite=True, actor_is_admin=True
        )
    assert "ssl=true at its end" in out["errors"][0]["error"]
    assert SECRET not in str(out) + caplog.text


@pytest.mark.parametrize("message", [UNREAD_OPTION, SSL_TWICE, INVALID_SSL])
def test_message_survives_the_masks(message: str) -> None:
    shown = f"Invalid configuration: {message}"
    assert mask_credentials(shown) == shown
    assert scrub_text(shown) == shown
    assert MaintenanceJobCoreService.readable_error(shown) == shown


async def test_bulk_create_job(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    agent, owner = make_agent(), make_user(role="editor")
    db.add_all([agent, owner])
    await db.flush()
    job = MaintenanceJob(
        kind=MaintenanceJobKind.BULK_CHECK_CREATE,
        owner_id=owner.id,
        params={"agent_id": str(agent.id), "requests": [{"url": BAD}], "alert_ids": []},
    )
    db.add(job)
    await db.flush()
    with caplog.at_level(logging.DEBUG), pytest.raises(JobFailed) as failed:
        await bulk_check_create.handle(db, job)
    said = str(failed.value) + json.dumps(failed.value.progress) + caplog.text
    assert "ssl=true" in str(failed.value)
    assert SECRET not in said


async def test_mcp_create_refused_and_audited(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        text = await mcp.refused(
            "create_check",
            {
                "agent_id": str(agent.id),
                "display_name": "x",
                "check_type": "mysql",
                "target": BAD,
            },
        )
    assert "?ssl=true" in text
    assert SECRET not in text
    rows = (await db.execute(select(MCPToolCall))).scalars().all()
    assert rows
    for row in rows:
        kept = {c.name: str(getattr(row, c.name)) for c in row.__table__.columns}
        assert SECRET not in json.dumps(kept)


@pytest.mark.parametrize("action", ["update", "clone", "create"])
async def test_web_refusal_says_why(db: AsyncSession, action: str) -> None:
    good = await _legacy(db, "control-good")
    async with await forms._signed_in(db, "editor") as web:
        if action == "create":
            url, data = (
                "/checks/create",
                {
                    "agent_id": str(good.agent_id),
                    "check_type": "mysql",
                    "display_name": "new",
                    "target": BAD,
                    "interval": "60",
                    "timeout_seconds": "10",
                },
            )
        else:
            form = "edit-form" if action == "update" else "clone-form"
            page = await web.get(f"/checks/{good.id}/{form}")
            url = f"/checks/{good.id}/{action}"
            data = dict(forms._posted(page.text, None, target=BAD))
        answer = await web.post(url, data=data, headers={"HX-Request": "true"})
    said = answer.text + str(dict(answer.headers))
    assert answer.status_code == 422
    assert "ssl=true at its end" in said
    assert SECRET not in said


async def _create(db: AsyncSession, **fields: Any) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    await CheckCoreService.create_check(
        db, agent.id, CheckCreate(display_name="n", check_type="mysql", **fields)
    )


@pytest.mark.parametrize(
    "options",
    ["?sslmode=require", "&ssl=true", ";ssl=true", "%3Fssl=true", "/?ssl-mode=x"],
)
async def test_tls_asked_another_way_is_refused(db: AsyncSession, options: str) -> None:
    with pytest.raises(ValidationException):
        await _create(db, target=URL + options)


@pytest.mark.parametrize("conn", [" ", "\t", ""])
async def test_blank_connection_string_beside_bad_target(
    db: AsyncSession, conn: str
) -> None:
    with pytest.raises(ValidationException):
        await _create(db, target=BAD, connection_string=conn)


@pytest.mark.parametrize("tail", ["?", "#", "?&", "?ssl=true&", "?ssl=true#", "/"])
async def test_nothing_asked_is_taken(db: AsyncSession, tail: str) -> None:
    await _create(db, target=URL + tail)
