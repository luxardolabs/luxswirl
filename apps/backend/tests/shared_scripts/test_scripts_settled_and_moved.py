"""A script written for `page` alone goes on being served to an earlier agent across a
rollback; no ordinary change leaves a check both linked and with a script of its own; and
a bulk move is judged for every kind of check on what the agent it lands on can do."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.shared_script_core_service import SharedScriptCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_SCRIPT_PARAMS
from fixtures.envelope import api_body
from fixtures.factories import make_check
from shared_scripts.test_scripts_through_other_changes import _migration
from shared_scripts.test_shared_scripts import OWN, PARAMS, _check, _script
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import CHECKS, caller, holder, make_secret

pytestmark = pytest.mark.integration
OLDER = tuple(f for f in AGENT_FEATURES if f != FEATURE_SCRIPT_PARAMS)


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


@pytest.mark.parametrize("then", ["control-own", "edited", "as-is"])
async def test_downgraded_page_script_still_served_to_the_older_agent(
    db: AsyncSession, then: str
) -> None:
    """Written for `page` alone: the older agent ran it all through the rollback."""
    admin, agent = await caller(db), await holder(db)
    await _script(admin, code=OWN)
    how = {"script_code": OWN} if then == "control-own" else {"script_ref": "dash"}
    made = api_body(await _check(admin, agent, **how))
    await db.flush()

    def both(connection: Any) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            _migration().downgrade()
            _migration().upgrade()

    await (await db.connection()).run_sync(both)
    await db.execute(
        update(Agent).where(Agent.id == agent.id).values(features=list(OLDER))
    )
    await SharedScriptCoreService.settle_links(db)
    db.expire_all()
    if then == "edited":
        r = await admin.patch(f"{CHECKS}/{made['id']}", json={"description": "x"})
        assert r.status_code == 200, r.text
    agent = await db.get_one(Agent, UUID(made["agent_id"]))
    row = await db.get_one(Check, UUID(made["id"]))
    assert row.needed_features == frozenset()
    listed = await CheckApiCoreService.check_list_for_agent(
        db, agent.id, verified_key_hash=agent.api_key_hash, features=OLDER
    )
    assert [c.script_code for c in listed.checks] == [OWN]


@pytest.mark.parametrize("was_shared", [False, True])
async def test_own_page_script_after_rollback_served_to_older_agent(
    db: AsyncSession, was_shared: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    how = {"script_ref": "dash"} if was_shared else {"script_code": OWN + "  # one"}
    made = api_body(await _check(admin, agent, **how))
    # The older server, with the older agent: an admin gives it a script for page alone.
    await db.execute(
        update(Check).where(Check.id == UUID(made["id"])).values(script_code=OWN)
    )
    await db.execute(
        update(Agent).where(Agent.id == agent.id).values(features=list(OLDER))
    )
    await SharedScriptCoreService.settle_links(db)
    db.expire_all()
    agent = await db.get_one(Agent, UUID(made["agent_id"]))
    listed = await CheckApiCoreService.check_list_for_agent(
        db, agent.id, verified_key_hash=agent.api_key_hash, features=OLDER
    )
    assert [c.script_code for c in listed.checks] == [OWN]


KINDS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "tls": ("tcp", "192.0.2.1:443", {"tls": True}),
    "headers": ("http", "http://192.0.2.1/", {"headers": {"X-A": "b"}}),
    "statuses": ("http", "http://192.0.2.1/", {"accepted_statuses": ["2xx", "404"]}),
    "assertions": (
        "http",
        "http://192.0.2.1/",
        {"assertions": [{"on": "body", "op": "contains", "value": "x"}]},
    ),
    "secret": (
        "http",
        "https://192.0.2.1/",
        {"headers": {"Authorization": "Bearer {{secret:db}}"}},
    ),
}


@pytest.mark.parametrize("able", [False, True])
@pytest.mark.parametrize("mode", ["manual", "replicate", "distribute"])
@pytest.mark.parametrize("kind", list(KINDS))
async def test_bulk_move_matrix(
    db: AsyncSession, kind: str, mode: str, able: bool
) -> None:
    admin, a = await caller(db), await holder(db, "a", tags=["pool"])
    b = await holder(db, "b")
    if not able and kind != "secret":
        b.features = []
    await db.flush()
    if kind == "secret":
        r = await make_secret(
            admin, *([a, b] if able else [a]), origins=["https://192.0.2.1"]
        )
        assert r.status_code == 201, r.text
    check_type, target, config = KINDS[kind]
    place: dict[str, Any] = (
        {}
        if mode == "manual"
        else {"assignment_mode": mode, "agent_selector": {"tags": ["pool"]}}
    )
    rows = [
        make_check(
            agent_id=a.id,
            display_name="p1",
            check_type="ping",
            target="192.0.2.1",
            tags=["o"],
        ),
        make_check(
            agent_id=a.id,
            display_name="k1",
            check_type=check_type,
            target=target,
            check_config=config,
            tags=["o"],
            **place,
        ),
        make_check(
            agent_id=a.id,
            display_name="p2",
            check_type="ping",
            target="192.0.2.1",
            tags=["o"],
        ),
        make_check(
            agent_id=a.id,
            display_name="k2",
            check_type=check_type,
            target=target,
            check_config=config,
            tags=["o"],
            **place,
        ),
        make_check(
            agent_id=a.id,
            display_name="p3",
            check_type="ping",
            target="192.0.2.1",
            tags=["o"],
        ),
    ]
    db.add_all(rows)
    a.checks_updated_at = b.checks_updated_at = None
    await db.flush()
    ids, a_id, b_id = [r.id for r in rows], a.id, b.id
    out = await CheckCoreService.bulk_modify(
        db,
        ids,
        CheckUpdate(interval_seconds=77, tags=["n"]),
        new_agent_id=b_id,
        actor_is_admin=False,
    )
    await db.flush()
    db.expire_all()
    # A placed check runs where its selector says, whoever owns it.
    refused = mode == "manual" and not able
    for n, i in enumerate(ids):
        row = await db.get_one(Check, i)
        stays = refused and n in (1, 3)
        assert (row.agent_id, row.interval_seconds == 77, row.tags) == (
            (a_id, False, ["o"]) if stays else (b_id, True, ["n"])
        ), (n, out)
    assert out["success_count"] == (3 if refused else 5), out
    assert out["failure_count"] == len(out["errors"]) == (2 if refused else 0)
    assert out["changed_ids"] == ([ids[0], ids[2], ids[4]] if refused else ids)
    for i in (a_id, b_id):
        assert (await db.get_one(Agent, i)).checks_updated_at is not None


async def test_only_refused_moves_stamp_no_agent(db: AsyncSession) -> None:
    a, b = await holder(db, "a"), await holder(db, "b")
    b.features = []
    row = make_check(
        agent_id=a.id,
        check_type="tcp",
        target="192.0.2.1:443",
        check_config={"tls": True},
    )
    db.add(row)
    a.checks_updated_at = b.checks_updated_at = None
    await db.flush()
    a_id, b_id = a.id, b.id
    out = await CheckCoreService.bulk_modify(
        db, [row.id], CheckUpdate(), new_agent_id=b_id, actor_is_admin=False
    )
    assert out["success_count"] == 0
    await db.flush()
    db.expire_all()
    for i in (a_id, b_id):
        assert (await db.get_one(Agent, i)).checks_updated_at is None


async def test_no_ordinary_path_leaves_a_link_and_a_script(db: AsyncSession) -> None:
    admin, a, b = await caller(db), await holder(db), await holder(db, "b")
    await _script(admin)
    await _script(admin, "two")
    ids = []
    for n in range(6):
        r = await _check(
            admin, a, display_name=f"c{n}", script_ref="dash", script_params=PARAMS
        )
        ids.append(api_body(r)["id"])
    ok = []
    ok.append(await admin.patch(f"{CHECKS}/{ids[0]}", json={"script_code": OWN}))
    ok.append(await admin.patch(f"{CHECKS}/{ids[0]}", json={"script_ref": "two"}))
    ok.append(await admin.patch(f"{CHECKS}/{ids[1]}", json={"check_type": "http"}))
    ok.append(
        await admin.patch(
            f"{CHECKS}/{ids[1]}", json={"check_type": "synthetic", "script_ref": "two"}
        )
    )
    ok.append(
        await admin.post(
            f"{CHECKS}/{ids[2]}/clone", json={"display_name": "k", "script_code": OWN}
        )
    )
    ok.append(await admin.post(f"{CHECKS}/{ids[3]}/clone", json={"display_name": "l"}))
    ok.append(await admin.post(f"{CHECKS}/{ids[3]}/disable"))
    for r in ok:
        assert r.status_code in (200, 201), r.text
    for change, to in (
        (CheckUpdate(script_ref="two"), b.id),
        (CheckUpdate(script_code=OWN), a.id),
        (CheckUpdate(script_ref="dash"), None),
    ):
        out = await CheckCoreService.bulk_modify(
            db, [UUID(i) for i in ids[4:]], change, new_agent_id=to, actor_is_admin=True
        )
        assert out["errors"] == [], out
    await db.flush()
    linked = select(func.count()).select_from(Check).where(Check.script_id.is_not(None))
    before = await db.scalar(linked)
    assert before == 7
    for _ in range(2):
        await SharedScriptCoreService.settle_links(db)
    assert await db.scalar(linked) == before
