"""A check judged by several statuses: which changes ask an agent whether it can,
the check going out in an export and back, and an agent that says it wrongly."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.notifications.providers.base import NotificationContext
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from checks import test_accepted_statuses as base
from checks import test_accepted_statuses_agent_versions as versions
from checks import test_accepted_statuses_old_agents as olds
from fixtures.factories import (
    make_alert_check_mapping,
    make_check,
    make_check_result,
)
from fixtures.outbox import deliver_in
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new, old, sent = base.api, base.new, base.old, versions.sent
CHECKS, SEVERAL, URL = base.CHECKS, base.SEVERAL, base.URL
AGENTS = "/api/v1/admin/agents"
EDGE = {"tags": ["edge"]}
FEATURE = ["accepted-statuses"]
MIGRATIONS = str(Path(__file__).resolve().parents[2] / "alembic")


async def _runs_somewhere(db: AsyncSession, check: Check) -> bool:
    agents = (await db.scalars(select(Agent))).all()
    return any([check.id in await olds._served(db, agent) for agent in agents])


# ── a placed check narrowed to the agent that cannot judge it ─────────


@pytest.mark.parametrize("features", [FEATURE, []], ids=["control", "too-old"])
@pytest.mark.parametrize("mode", ["replicate", "distribute"])
@pytest.mark.parametrize("how", ["manual", "selector", "import"])
async def test_a_check_is_not_narrowed_to_an_agent_that_cannot_judge_it(
    db: AsyncSession,
    api: AsyncClient,
    new: Agent,
    old: Agent,
    features: list[str],
    mode: str,
    how: str,
) -> None:
    """Owned by the second agent, run by the first. Each step is an editor's own
    request; the last leaves only the agent that is never served it."""
    new.tags = ["edge"]
    old.features = features
    await db.flush()
    made = await base._create(
        api,
        old,
        accepted_statuses=SEVERAL,
        assignment_mode=mode,
        agent_selector=EDGE,
    )
    assert made.status_code == 201, made.text
    tagged = await api.patch(f"{AGENTS}/{old.id}", json={"tags": ["edge", "lab"]})
    assert tagged.status_code == 200, tagged.text
    check = (await db.scalars(select(Check))).one()
    assert await _runs_somewhere(db, check)

    if how == "import":
        entry = {
            "name": "c",
            "check_type": "http",
            "target": URL,
            "assignment_mode": "manual",
        }
        outcome = await CheckTransferCoreService.bulk_import_checks(
            db, old.id, [entry], overwrite=True, actor_is_admin=True
        )
        accepted, said = outcome["updated"] == 1, str(outcome)
    else:
        change: dict[str, Any] = (
            {"assignment_mode": "manual"}
            if how == "manual"
            else {"agent_selector": {"tags": ["lab"]}}
        )
        answer = await api.patch(f"{CHECKS}/{check.id}", json=change)
        accepted, said = answer.status_code == 200, answer.text
        assert accepted or "old-agent" in said, said
    if features:
        assert accepted, said
    await db.refresh(check)
    assert not accepted or await _runs_somewhere(db, check), (
        "the change was saved, and the check now runs on no agent"
    )


# ── the same call sets the list and brings the agent ─────────────────


@pytest.mark.parametrize("features", [FEATURE, []], ids=["control", "too-old"])
@pytest.mark.parametrize(
    "how", ["list+selector", "type", "to-replicate", "move", "move-placed-then-manual"]
)
async def test_an_agent_brought_with_the_change_is_asked(
    db: AsyncSession,
    api: AsyncClient,
    new: Agent,
    old: Agent,
    features: list[str],
    how: str,
) -> None:
    old.tags, old.features = ["edge"], features
    new.tags = ["core"]
    check = make_check(
        agent_id=old.id if how == "type" else new.id,
        display_name="c",
        check_type="ping" if how == "type" else "http",
        target="192.0.2.10" if how == "type" else URL,
        check_config=None
        if how in ("type", "list+selector")
        else {"accepted_statuses": SEVERAL},
    )
    if how == "move-placed-then-manual":
        check.assignment_mode = "replicate"
        check.agent_selector = {"tags": ["core"]}
    db.add(check)
    await db.flush()
    if how.startswith("move"):
        outcome = await CheckCoreService.bulk_modify(
            db, [check.id], CheckUpdate(), old.id, actor_is_admin=True
        )
        if how == "move":
            assert outcome["success_count"] == (1 if features else 0), outcome
            return
        assert outcome["success_count"] == 1
        body: dict[str, Any] = {"assignment_mode": "manual"}
    elif how == "type":
        body = {"check_type": "http", "target": URL, "accepted_statuses": SEVERAL}
    elif how == "list+selector":
        body = {
            "accepted_statuses": SEVERAL,
            "assignment_mode": "replicate",
            "agent_selector": EDGE,
        }
    else:
        body = {
            "assignment_mode": "replicate",
            "agent_selector": {"tags": ["edge", "core"], "match_mode": "any"},
        }
    answer = await api.patch(f"{CHECKS}/{check.id}", json=body)
    assert answer.status_code == (200 if features else 422), answer.text


# ── export and import ──────────────────────────────────────────


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
@pytest.mark.parametrize("selector", [None, {}])
async def test_a_placed_check_names_its_agents(
    db: AsyncSession,
    api: AsyncClient,
    new: Agent,
    mode: str,
    selector: dict[str, Any] | None,
) -> None:
    """One that names none is refused, made or changed; one stored so is still
    edited, and does not stop its agent's export."""
    placed = {"assignment_mode": mode, "agent_selector": selector}
    refused = await base._create(api, new, **placed)
    assert (refused.status_code, "agent_selector" in refused.text) == (422, True)
    check = await versions._placed(db, new, "manual", None)
    changed = await api.patch(f"{CHECKS}/{check.id}", json=placed)
    assert changed.status_code == 422, changed.text

    await db.refresh(check)
    check.assignment_mode = mode
    await db.flush()
    edited = await api.patch(f"{CHECKS}/{check.id}", json={"description": "x"})
    assert edited.status_code == 200, edited.text
    (entry,) = (await CheckTransferCoreService.export_document(db, new.id)).checks
    assert (entry.assignment_mode, entry.agent_selector) == (None, None)


@pytest.mark.parametrize("onto", ["same", "other-new", "other-old"])
async def test_a_manual_check_goes_round(
    db: AsyncSession, new: Agent, old: Agent, onto: str
) -> None:
    other = await base._agent(db, "other", new=True)
    check = await versions._placed(db, new, "manual", EDGE)
    document = await CheckTransferCoreService.export_document(db, new.id)
    entries = document.model_dump(mode="json")["checks"]
    target = {"same": new, "other-new": other, "other-old": old}[onto]
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db, target.id, entries, overwrite=True, actor_is_admin=True
    )
    if onto == "other-old":
        assert "old-agent" in str(outcome["errors"]), outcome
        return
    assert not outcome["errors"], outcome
    await db.refresh(check)
    copy = (await db.scalars(select(Check).where(Check.agent_id == target.id))).one()
    assert (copy.assignment_mode, copy.accepted_statuses) == ("manual", SEVERAL)


@pytest.mark.parametrize("first_fails", [False, True])
async def test_a_file_naming_a_check_twice(
    db: AsyncSession, old: Agent, new: Agent, first_fails: bool
) -> None:
    agent = old if first_fails else new
    if first_fails:
        await base._stored(db, old, expected_status=200)
    entry = {"name": "c", "check_type": "http", "target": URL}
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db,
        agent.id,
        [
            {**entry, "accepted_statuses": SEVERAL},
            {**entry, "expected_status": 204},
        ],
        overwrite=True,
        actor_is_admin=True,
    )
    assert len(outcome["errors"]) == int(first_fails), outcome
    check = (await db.scalars(select(Check))).one()
    await db.refresh(check)
    assert check.check_config == {"expected_status": 204}


@pytest.mark.parametrize("refused", [False, True], ids=["control", "parent-refused"])
@pytest.mark.parametrize("child_stored", [False, True], ids=["made", "replaced"])
async def test_a_child_is_linked_to_a_parent_whose_own_entry_is_refused(
    db: AsyncSession, old: Agent, refused: bool, child_stored: bool
) -> None:
    """An export of an updated agent, imported with Replace onto one that is not:
    the parent's list is refused, and the parent stays as it was. The child names
    it, has no list, and is made."""
    if not refused:
        old.features = FEATURE
    parent = await base._stored(db, old, expected_status=200)
    parent_id = parent.id
    if child_stored:
        db.add(
            make_check(
                agent_id=old.id, display_name="child", check_type="http", target=URL
            )
        )
    await db.commit()
    entry = {"check_type": "http", "target": URL}
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db,
        old.id,
        [
            {**entry, "name": "c", "accepted_statuses": SEVERAL},
            {**entry, "name": "child", "depends_on": "c"},
        ],
        overwrite=True,
        actor_is_admin=True,
    )
    failed = {e["check"]: e["error"] for e in outcome["errors"]}
    assert ("c" in failed) == refused, outcome
    child_parent = await db.scalar(
        select(Check.depends_on_check_id).where(Check.display_name == "child")
    )
    assert "child" not in failed, failed["child"]
    assert child_parent == parent_id


# ── malformed features ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("features", "status"),
    [
        (FEATURE, 200),
        ([], 200),
        (None, 422),
        (["a\x00b"], 422),
        ([f"f{n}" for n in range(51)], 422),
        (["x" * 65], 422),
        ([None], 422),
        ("accepted-statuses", 422),
    ],
)
async def test_malformed_features_are_refused_and_not_stored(
    db: AsyncSession, api: AsyncClient, features: Any, status: int
) -> None:
    agent = await base._agent(db, "edge", new=False, approval_status="pending")
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    headers = {"Authorization": f"Bearer {key}"}
    beat = {
        "agent_id": str(agent.id),
        "timestamp": utc_now().isoformat(),
        "status": "online",
        "features": features,
    }
    answer = await api.post("/api/v1/agent/heartbeat", json=beat, headers=headers)
    assert answer.status_code == status, answer.text
    await db.refresh(agent)
    assert agent.features == (features if status == 200 else None)
    if isinstance(features, list) and None not in features:
        fetched = await api.get(
            "/api/v1/agent/checks",
            params={"agent_id": str(agent.id), "features": features},
            headers=headers,
        )
        assert fetched.status_code == status, fetched.text


# ── silence ───────────────────────────────────────────────────


async def _pass(db: AsyncSession) -> None:
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)


async def test_an_agent_too_old_is_announced_offline_once(
    db: AsyncSession, new: Agent, old: Agent, sent: list[NotificationContext]
) -> None:
    new.tags = old.tags = ["edge"]
    first, second = await olds._placed(db, new, "replicate", 2)
    old.last_seen = utc_now() - timedelta(minutes=10)
    await versions._alert(db, "agent_offline", first)
    mapping = make_alert_check_mapping(
        alert_id=(await db.scalars(text("SELECT id FROM alerts"))).one(),
        check_id=second.id,
    )
    db.add(mapping)
    await db.flush()
    await _pass(db)
    await _pass(db)
    assert [(c.agent_id, c.is_recovery) for c in sent] == [(old.id, False)]


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
async def test_a_check_no_agent_can_judge_is_told_of(
    db: AsyncSession, new: Agent, old: Agent, sent: list[NotificationContext], mode: str
) -> None:
    new.tags = old.tags = ["edge"]
    new.features = []
    check = await versions._placed(db, new, mode, EDGE)
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=new.id,
            timestamp=utc_now() - timedelta(minutes=30),
        )
    )
    old.last_seen = utc_now() - timedelta(minutes=10)
    await versions._alert(db, "no_data", check)
    await _pass(db)
    assert [c.status for c in sent] == ["no_data"]


# ── the documented downgrade, and up again ──────────────────────────


async def test_the_documented_downgrade_and_up_again(
    db: AsyncSession, new: Agent
) -> None:
    await base._stored(db, new, expected_status=200)
    agent_id = new.id
    scripts = ScriptDirectory(MIGRATIONS)
    down = list(scripts.iterate_revisions("a7c3e91d5f28", "4e8b1d7c2a90"))
    assert down[0].revision == "a7c3e91d5f28"

    def run(sync: Any, revisions: list[Any], step: str) -> None:
        with Operations.context(MigrationContext.configure(sync.connection())):
            for revision in revisions:
                getattr(revision.module, step)()

    has = text(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'agents' AND column_name = 'features'"
    )
    await db.run_sync(lambda s: run(s, down, "downgrade"))
    db.expunge_all()
    assert (await db.execute(has)).scalar_one() == 0
    await db.run_sync(lambda s: run(s, down[::-1], "upgrade"))
    assert (await db.execute(has)).scalar_one() == 1
    agent = await db.get(Agent, UUID(str(agent_id)))
    assert agent is not None and agent.features is None
