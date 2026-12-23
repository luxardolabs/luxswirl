"""A check judged by several statuses as its agents change version, and the edits
that leave who judges it alone: those are saved, and a refused one leaves nothing."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.db.database import AsyncSessionLocal
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import ApiTokenAccess
from app.notifications.providers.base import NotificationContext
from app.schemas.agent_schema import AgentHeartbeat
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_outage_core_service import CheckOutageCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from checks import test_accepted_statuses as base
from checks.test_check_forms_save_what_they_show import _posted, _signed_in
from fixtures.factories import (
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_provider,
    make_user,
)
from fixtures.outbox import deliver_in
from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new, old = base.api, base.new, base.old
CHECKS, SEVERAL, URL = base.CHECKS, base.SEVERAL, base.URL
EDGE = {"tags": ["edge", "eu"]}
FEATURE = ["accepted-statuses"]


@pytest.fixture
def sent() -> Iterator[list[NotificationContext]]:
    contexts: list[NotificationContext] = []

    async def _send(self: object, context: NotificationContext) -> bool:
        contexts.append(context)
        return True

    with patch(
        "app.notifications.providers.webhook.WebhookNotificationProvider.send", _send
    ):
        yield contexts


async def _placed(
    db: AsyncSession, agent: Agent, mode: str, selector: dict[str, Any] | None
) -> Check:
    check = make_check(
        agent_id=agent.id,
        display_name="placed",
        check_type="http",
        target=URL,
        check_config={"accepted_statuses": list(SEVERAL)},
        assignment_mode=mode,
        agent_selector=selector,
    )
    check.created_at = utc_now() - timedelta(days=1)
    db.add(check)
    await db.flush()
    return check


async def _columns(model: type[Any], row_id: UUID) -> dict[str, Any]:
    async with AsyncSessionLocal() as fresh:
        row = await fresh.get(model, row_id)
        assert row is not None
        return {a.key: getattr(row, a.key) for a in inspect(model).column_attrs}


# ── an edit that changes nothing about who judges the check, or by what ──────


@pytest.mark.parametrize("features", [FEATURE, []], ids=["control", "too-old"])
@pytest.mark.parametrize(
    ("mode", "stored", "sent_fields"),
    [
        # the same selector with its default spelled out, as the web form writes it
        (
            "replicate",
            EDGE,
            {"agent_selector": {**EDGE, "match_mode": "all"}},
        ),
        ("replicate", EDGE, {"agent_selector": {"tags": ["eu", "edge"]}}),
        ("manual", None, {"accepted_statuses": ["401", "200", "3xx"]}),
        ("manual", EDGE, {"assignment_mode": "manual", "agent_selector": None}),
    ],
    ids=["default-spelled-out", "tags-reordered", "statuses-reordered", "leftover"],
)
async def test_an_edit_that_moves_nothing_is_saved(
    db: AsyncSession,
    api: AsyncClient,
    new: Agent,
    features: list[str],
    mode: str,
    stored: dict[str, Any] | None,
    sent_fields: dict[str, Any],
) -> None:
    new.tags = ["edge", "eu"]
    check = await _placed(db, new, mode, stored)
    new.features = features
    await db.flush()
    answer = await api.patch(
        f"{CHECKS}/{check.id}", json={"description": "x", **sent_fields}
    )
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize("features", [FEATURE, []], ids=["control", "too-old"])
async def test_an_import_replaces_the_description_of_a_check_once_replicated(
    db: AsyncSession, new: Agent, features: list[str]
) -> None:
    """Made replicated, turned manual in the web form (its selector stays), then an
    import file changes its description with Replace."""
    new.tags = ["edge", "eu"]
    check = await _placed(db, new, "replicate", EDGE)
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        # choosing Manual empties the selector's container: its field is not posted
        fields = [
            f
            for f in _posted(page.text, None, assignment_mode="manual")
            if f[0] != "agent_selector"
        ]
        data: dict[str, list[str]] = {}
        for name, value in fields:
            data.setdefault(name, []).append(value)
        saved = await web.post(
            f"/checks/{check.id}/update", data=data, headers={"HX-Request": "true"}
        )
        assert saved.status_code == 200
    await db.refresh(check)
    assert (check.assignment_mode, check.agent_selector) == ("manual", EDGE)

    new.features = features
    await db.flush()
    entry = {
        "name": "placed",
        "check_type": "http",
        "target": URL,
        "assignment_mode": "manual",
        "description": "edited",
    }
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db, new.id, [entry], overwrite=True, actor_is_admin=True
    )
    assert outcome["updated"] == 1, outcome


@pytest.mark.parametrize("features", [FEATURE, []], ids=["control", "too-old"])
@pytest.mark.parametrize("mode", ["replicate", "distribute"])
async def test_a_placed_check_changes_owner_when_nothing_else_changes(
    db: AsyncSession, new: Agent, features: list[str], mode: str
) -> None:
    """Who runs it is its selector's, whoever owns it: a move changes no runner."""
    new.tags = ["edge", "eu"]
    second = await base._agent(db, "second", new=True, tags=["edge", "eu"])
    laggard = await base._agent(db, "laggard", new=True, tags=["edge", "eu"])
    check = await _placed(db, new, mode, EDGE)
    laggard.features = features
    await db.flush()
    before = await AgentAssignmentCoreService.agents_running(db, check)
    outcome = await CheckCoreService.bulk_modify(
        db, [check.id], CheckUpdate(), second.id, actor_is_admin=True
    )
    assert outcome["success_count"] == 1, outcome["errors"]
    assert await AgentAssignmentCoreService.agents_running(db, check) == before


# ── agents whose features flip ───────────────────────────────────────────────


async def _alert(db: AsyncSession, trigger: str, check: Check) -> None:
    alert = make_alert(trigger_type=trigger, trigger_config={"missed_intervals": 3})
    provider = make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add_all(
        [
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
            make_alert_check_mapping(alert_id=alert.id, check_id=check.id),
        ]
    )
    await db.flush()


async def _beat(db: AsyncSession, agent: Agent, features: list[str]) -> None:
    await AgentCoreService.update_from_heartbeat(
        db,
        agent.id,
        AgentHeartbeat(
            agent_id=agent.id,
            timestamp=utc_now(),
            status="online",
            features=features,
        ),
    )
    await db.flush()


@pytest.mark.parametrize("back", [FEATURE, []], ids=["control", "older-version"])
@pytest.mark.parametrize("mode", ["replicate", "distribute"])
async def test_an_agent_announced_offline_is_announced_back(
    db: AsyncSession,
    new: Agent,
    sent: list[NotificationContext],
    back: list[str],
    mode: str,
) -> None:
    """Its host is down while its older version is put back: the outage is announced,
    then the agent heartbeats again."""
    new.tags = ["edge", "eu"]
    second = await base._agent(db, "second", new=True, tags=["edge", "eu"])
    check = await _placed(db, new, mode, EDGE)
    db.add(make_check_result(check_id=check.id, agent_id=new.id))
    second.last_seen = utc_now() - timedelta(minutes=10)
    await _alert(db, "agent_offline", check)
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)
    assert [c.is_recovery for c in sent] == [False]

    await _beat(db, second, back)
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)
    assert [c.is_recovery for c in sent] == [False, True], "never told it is back"


@pytest.mark.parametrize("was", ["restarted", "upgraded"])
async def test_what_a_starting_agent_is_served_before_and_after_its_first_heartbeat(
    db: AsyncSession, new: Agent, was: str
) -> None:
    """The first fetch misses a check the first heartbeat gives it, as it did for a
    restart after a clean stop before features existed."""
    new.tags = ["edge", "eu"]
    await base._agent(db, "second", new=True, tags=["edge", "eu"])
    check = await _placed(db, new, "distribute", EDGE)
    pool = [new, *(a for a in await _agents(db) if a.id != new.id)]
    while AgentAssignmentCoreService.get_assigned_agent_for_check(check, pool) != new:
        await db.delete(check)
        await db.flush()
        check = await _placed(db, new, "distribute", EDGE)
    if was == "upgraded":
        new.features = []
    else:
        new.status = "offline"
    await db.flush()

    async def served() -> bool:
        listed = await CheckApiCoreService.check_list_for_agent(
            db, new.id, verified_key_hash=new.api_key_hash, features=FEATURE
        )
        return check.id in {c.id for c in listed.checks}

    before = await served()
    await _beat(db, new, FEATURE)
    assert (before, await served()) == (False, True)


async def test_an_agent_put_back_to_an_older_version_hands_over_at_its_heartbeat(
    db: AsyncSession, new: Agent
) -> None:
    """Killed and started on its older image: its row still says it can judge."""
    new.tags = ["edge", "eu"]
    second = await base._agent(db, "second", new=True, tags=["edge", "eu"])
    check = await _placed(db, new, "distribute", EDGE)
    owner = AgentAssignmentCoreService.get_assigned_agent_for_check(
        check, [new, second]
    )
    assert owner is not None
    other = second if owner is new else new

    async def served(agent: Agent, features: list[str]) -> bool:
        listed = await CheckApiCoreService.check_list_for_agent(
            db, agent.id, verified_key_hash=agent.api_key_hash, features=features
        )
        return check.id in {c.id for c in listed.checks}

    assert (await served(owner, []), await served(other, FEATURE)) == (False, False)
    await _beat(db, owner, [])
    assert (await served(owner, []), await served(other, FEATURE)) == (False, True)


async def _agents(db: AsyncSession) -> list[Agent]:
    return list((await db.scalars(select(Agent))).all())


async def test_an_upgraded_agent_counts_before_it_has_run_the_check(
    db: AsyncSession, new: Agent
) -> None:
    """Paused for the edit, resumed, then updated: its last result is a failure by
    200, from before the list. Until it reports, it holds the check down again."""
    new.tags = ["edge", "eu"]
    second = await base._agent(db, "second", new=False, tags=["edge", "eu"])
    check = await _placed(db, new, "replicate", EDGE)
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=second.id,
            success=False,
            timestamp=utc_now() - timedelta(hours=2),
        )
    )
    good = make_check_result(check_id=check.id, agent_id=new.id)
    db.add(good)
    await db.flush()
    assert (await CheckOutageCoreService.view(db, check, good)).up  # control
    await _beat(db, second, FEATURE)
    assert not (await CheckOutageCoreService.view(db, check, good)).up
    db.add(
        make_check_result(check_id=check.id, agent_id=second.id, timestamp=utc_now())
    )
    last = make_check_result(
        check_id=check.id, agent_id=new.id, timestamp=utc_now() + timedelta(seconds=1)
    )
    db.add(last)
    await db.flush()
    assert (await CheckOutageCoreService.view(db, check, last)).up


# ── what a refused change leaves ─────────────────────────────────────────


@pytest_asyncio.fixture
async def refused_scene(
    db: AsyncSession, old: Agent, new: Agent
) -> AsyncIterator[tuple[Check, Check, Agent, Agent]]:
    single = await base._stored(db, old, expected_status=200)
    listed = await base._stored(db, new, accepted_statuses=SEVERAL)
    listed.display_name = "listed"
    await db.commit()
    yield single, listed, old, new


@pytest.mark.parametrize("path", ["patch", "web", "bulk", "move", "import"])
async def test_a_refused_change_leaves_everything_as_it_was(
    db: AsyncSession,
    api: AsyncClient,
    refused_scene: tuple[Check, Check, Agent, Agent],
    path: str,
) -> None:
    single, listed, old, new = refused_scene
    ids = [(Check, single.id), (Check, listed.id), (Agent, old.id), (Agent, new.id)]
    before = [await _columns(model, row_id) for model, row_id in ids]
    change = {"accepted_statuses": SEVERAL, "description": "changed"}

    if path == "patch":
        answer = await api.patch(f"{CHECKS}/{single.id}", json=change)
        assert base._names_old_agent(answer)
    elif path == "web":
        async with await _signed_in(db, "editor") as web:
            await db.commit()
            page = await web.get(f"/checks/{single.id}/edit-form")
            data: dict[str, list[str]] = {}
            for name, value in _posted(
                page.text, None, expected_status="200, 401", description="changed"
            ):
                data.setdefault(name, []).append(value)
            answer = await web.post(
                f"/checks/{single.id}/update", data=data, headers={"HX-Request": "true"}
            )
        assert answer.status_code == 422, answer.status_code
    else:
        async with AsyncSessionLocal() as job:
            if path == "bulk":
                outcome = await CheckCoreService.bulk_modify(
                    job,
                    [single.id],
                    CheckUpdate(**change),
                    None,
                    actor_is_admin=True,
                )
                errors = outcome["errors"]
            elif path == "move":
                outcome = await CheckCoreService.bulk_modify(
                    job,
                    [listed.id],
                    CheckUpdate(description="changed"),
                    old.id,
                    actor_is_admin=True,
                )
                errors = outcome["errors"]
            else:
                outcome = await CheckTransferCoreService.bulk_import_checks(
                    job,
                    old.id,
                    [{"name": "c", "check_type": "http", "target": URL, **change}],
                    overwrite=True,
                    actor_is_admin=True,
                )
                errors = [e["error"] for e in outcome["errors"]]
            await job.commit()
        assert "old-agent" in str(errors[0]), errors
    assert [await _columns(model, row_id) for model, row_id in ids] == before


# ── who can read the names ───────────────────────────────────────────────


async def test_every_token_that_can_be_refused_can_read_agents(
    db: AsyncSession, old: Agent
) -> None:
    """Each access choice of the web form, for each role."""
    check = await base._stored(db, old, expected_status=200)
    seen = {}
    for role in ("viewer", "editor", "admin"):
        user = make_user(role=role)
        db.add(user)
        await db.flush()
        for access in ApiTokenAccess:
            limiter.reset()
            _, token = await ApiTokenCoreService.create_token(
                db,
                user.id,
                ApiTokenCreate(name="t", scopes=ApiTokenCoreService.scopes_for(access)),
            )
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url=f"https://{settings.allowed_hosts[0]}",
                headers={"Authorization": f"Bearer {token}"},
            ) as client:
                told = await client.patch(
                    f"{CHECKS}/{check.id}", json={"accepted_statuses": SEVERAL}
                )
                read = await client.get(f"/api/v1/admin/agents/{old.id}")
            seen[role, access.value] = (told.status_code, read.status_code)
            assert "old-agent" not in told.text or "old-agent" in read.text
    assert seen == {
        (role, access): (
            403 if role == "viewer" or access == "read" else 422,
            200,
        )
        for role in ("viewer", "editor", "admin")
        for access in ("read", "write", "full")
    }


async def test_an_agent_whose_check_once_was_replicated_can_be_exported(
    db: AsyncSession, new: Agent
) -> None:
    """Made manual, it keeps the selector it had; the export leaves it out."""
    await _placed(db, new, "manual", EDGE)
    document = await CheckTransferCoreService.export_document(db, new.id)
    (entry,) = document.checks
    assert (entry.assignment_mode, entry.agent_selector) == ("manual", None)
