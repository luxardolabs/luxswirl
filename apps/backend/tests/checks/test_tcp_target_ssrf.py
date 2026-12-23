"""A TCP check never points at a cloud-metadata address, however its host and
port are written and whichever path writes them.

The port is put in the stored target before the target is vetted, so what is
judged is what the agent would connect to. Each refusal here is the network
protection's own (`CheckTargetBlockedError`), never another rule's.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.check_target_validator import CheckTargetBlockedError
from app.core.error_summary import error_summary
from app.models.check_model import Check
from app.schemas.check_schema import BulkCheckCreateRequest, CheckCreate, CheckUpdate
from app.services.core import check_core_service, check_transfer_core_service
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_preview_core_service import CheckPreviewCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SAFE = "192.0.2.10"
# The metadata address as a person can write it, and as IPv6 carries it.
HOSTS = {
    "plain": "169.254.169.254",
    "one number": "2852039166",
    "hex": "0xa9fea9fe",
    "octal": "0251.0376.0251.0376",
    "fullwidth": "\uff11\uff16\uff19.254.169.254",
    "mapped": "::ffff:a9fe:a9fe",
    "mapped dotted": "::ffff:169.254.169.254",
    "nat64": "64:ff9b::a9fe:a9fe",
    "6to4": "2002:a9fe:a9fe::1",
    "link-local with a zone": "fe80::1%eth0",
}
EACH_HOST = pytest.mark.parametrize("host", HOSTS.values(), ids=HOSTS.keys())


def _with_port(host: str, port: int = 80) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _written(host: str) -> list[dict[str, Any]]:
    """Every way a request gives `host` and port 80."""
    ways: list[dict[str, Any]] = [
        {"target": _with_port(host)},
        {"target": host, "port": 80},
        {"target": _with_port(host), "port": 80},
        {"target": f"tcp://{_with_port(host)}"},
        {"target": f" {_with_port(host)} "},
    ]
    if ":" in host:
        ways.append({"target": f"[{host}]", "port": 80})
    return ways


@pytest_asyncio.fixture
async def agent_id(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


async def _stored(
    db: AsyncSession, agent_id: UUID, target: str, **fields: Any
) -> Check:
    check = make_check(
        agent_id=agent_id, **{"check_type": "tcp", "target": target, **fields}
    )
    db.add(check)
    await db.flush()
    return check


@EACH_HOST
async def test_a_create_is_blocked(db: AsyncSession, agent_id: UUID, host: str) -> None:
    for way in _written(host):
        with pytest.raises(CheckTargetBlockedError):
            await CheckCoreService.create_check(
                db, agent_id, CheckCreate(display_name="c", check_type="tcp", **way)
            )


@EACH_HOST
async def test_an_update_is_blocked(
    db: AsyncSession, agent_id: UUID, host: str
) -> None:
    check = await _stored(db, agent_id, _with_port(SAFE))
    for way in _written(host):
        with pytest.raises(CheckTargetBlockedError):
            await CheckCoreService.update_check(db, check.id, CheckUpdate(**way))
    await db.refresh(check)
    assert check.target == _with_port(SAFE)


@EACH_HOST
@pytest.mark.parametrize("with_port", [True, False])
async def test_a_port_sent_alone_judges_the_stored_target_again(
    db: AsyncSession, agent_id: UUID, host: str, with_port: bool
) -> None:
    """A target stored before the setting, or by hand, is not carried forward."""
    stored = _with_port(host, 22) if with_port else host
    check = await _stored(db, agent_id, stored)
    with pytest.raises(CheckTargetBlockedError):
        await CheckCoreService.update_check(db, check.id, CheckUpdate(port=80))
    await db.refresh(check)
    assert check.target == stored


@EACH_HOST
async def test_a_retype_is_blocked(db: AsyncSession, agent_id: UUID, host: str) -> None:
    check = await _stored(db, agent_id, host, check_type="ping")
    with pytest.raises(CheckTargetBlockedError):
        await CheckCoreService.update_check(
            db, check.id, CheckUpdate(check_type="tcp", port=80)
        )


@EACH_HOST
async def test_a_clone_is_blocked(db: AsyncSession, agent_id: UUID, host: str) -> None:
    safe = await _stored(db, agent_id, _with_port(SAFE))
    for way in _written(host):
        with pytest.raises(CheckTargetBlockedError):
            await CheckCoreService.clone_check(
                db, safe.id, agent_id, CheckUpdate(display_name="clone", **way)
            )
    at_it = await _stored(db, agent_id, _with_port(host, 22))
    for way in ({}, {"port": 80}):
        with pytest.raises(CheckTargetBlockedError):
            await CheckCoreService.clone_check(
                db, at_it.id, agent_id, CheckUpdate(display_name="clone", **way)
            )


@pytest.fixture
def raised(monkeypatch: pytest.MonkeyPatch) -> list[type[Exception]]:
    """The error of each item a bulk create or an import refused: both keep it as
    text alone (`error_summary`)."""
    seen: list[type[Exception]] = []

    def summary(error: Exception) -> str:
        seen.append(type(error))
        return error_summary(error)

    for module in (check_core_service, check_transfer_core_service):
        monkeypatch.setattr(module, "error_summary", summary)
    return seen


@EACH_HOST
async def test_a_bulk_create_and_its_preview_are_blocked(
    db: AsyncSession, agent_id: UUID, host: str, raised: list[type[Exception]]
) -> None:
    url = f"tcp://{_with_port(host)}"
    made = await CheckCoreService.bulk_create_checks(
        db, agent_id, [BulkCheckCreateRequest(url=url)]
    )
    assert made.succeeded == 0
    assert raised == [CheckTargetBlockedError]

    (row,) = await CheckPreviewCoreService.bulk_preview_checks(db, [url])
    assert row["validation_status"] == "error", row
    assert "cloud metadata" in row["validation_message"], row


@EACH_HOST
async def test_an_import_is_blocked(
    db: AsyncSession, agent_id: UUID, host: str, raised: list[type[Exception]]
) -> None:
    await _stored(db, agent_id, _with_port(SAFE), display_name="kept")
    ways = _written(host)
    entries = [
        {"name": f"new-{n}", "check_type": "tcp", **way} for n, way in enumerate(ways)
    ] + [{"name": "kept", "check_type": "tcp", **ways[1]}]
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db, agent_id, entries, overwrite=True, actor_is_admin=True
    )
    assert (outcome["created"], outcome["updated"]) == (0, 0), outcome
    assert raised == [CheckTargetBlockedError] * len(entries)
    checks = await CheckCoreService.list_checks_for_agent(db, agent_id)
    assert [c.target for c in checks] == [_with_port(SAFE)]
