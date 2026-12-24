"""What the admin API holds an alert to, past the shape of its body.

- A snooze, however often repeated, ends within a day.
- A trigger_config fits its trigger type, or evaluation would raise on it for
  every alert on the check.
- An alert's synthetic checks are attached and detached by an admin alone.
- A provider deleted elsewhere drops out of an alert's providers.
- Whether an alert is global is fixed when it is created.
- A field sent as null is cleared; a required one cannot be.
- Two replacements of an alert's providers at once leave one mapping, not a
  database error.
- A replacement of an alert's checks writes only the change it judged: a
  synthetic check attached after it read the list is not detached unjudged.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckBusyException
from app.core.rate_limit import limiter
from app.crud.alert_crud import AlertCRUD
from app.main import app
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_notification_mapping_model import AlertNotificationMapping
from app.models.check_model import Check
from app.models.notification_provider_model import NotificationProvider
from app.schemas.admin_alert_schema import AdminAlertChecks
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.check_schema import CheckUpdate
from app.services.core.admin_alert_core_service import AdminAlertCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_core_service import CheckCoreService
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_check,
    make_notification_provider,
    make_user,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ALERTS = "/api/v1/admin/alerts"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _as(db: AsyncSession, role: str) -> dict[str, str]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def _check(db: AsyncSession, **overrides) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, **overrides)
    db.add(check)
    await db.flush()
    return check.id


async def _synthetic(db: AsyncSession) -> UUID:
    return await _check(
        db,
        check_type="synthetic",
        target="https://a.example",
        script_code="await page.goto('https://a.example')",
    )


async def _alert(db: AsyncSession, **overrides) -> UUID:
    alert = make_alert(**overrides)
    db.add(alert)
    await db.flush()
    return alert.id


# ── Snooze ───────────────────────────────────────────────────────────────────


async def test_a_snooze_ends_within_a_day_however_often_repeated(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    check = await _check(db)
    alert_id = await _alert(db)
    db.add(make_alert_check_mapping(alert_id=alert_id, check_id=check))
    await db.flush()
    url = f"{ALERTS}/{alert_id}/checks/{check}/snooze"

    for _ in range(5):
        last = await client.post(url, json={"minutes": 1440}, headers=viewer)

    until = datetime.fromisoformat(api_body(last)["snoozed_until"])
    assert until <= utc_now() + timedelta(days=1, minutes=1)


# ── trigger_config fits its trigger ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("trigger_type", "config"),
    [
        ("status_change", {"consecutive_failures": "3"}),
        ("status_change", {"consecutive_failures": 0}),
        ("status_change", {"on_status": ["broken"]}),
        ("status_change", {"on_status": ["success"]}),
        ("repeated_failure", {"on_status": ["success"]}),
        ("status_change", {"surprise": 1}),
        ("threshold", {"operator": ">"}),
        ("threshold", {"value": "1000"}),
        ("threshold", {"value": 5, "operator": "~"}),
        ("ssl_cert_expiry", {"days_thresholds": ["30"]}),
        ("ssl_cert_expiry", {"days_thresholds": [0]}),
        ("no_data", {"missed_intervals": "3"}),
        ("agent_offline", {"missed_intervals": 0}),
        ("status_change", {"check_filters": {"tags": "prod"}}),
    ],
)
async def test_a_config_that_does_not_fit_its_trigger_is_refused(
    db: AsyncSession, client: AsyncClient, trigger_type: str, config: dict
) -> None:
    editor = await _as(db, "editor")

    resp = await client.post(
        ALERTS,
        json={"name": "bad", "trigger_type": trigger_type, "trigger_config": config},
        headers=editor,
    )

    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize(
    ("trigger_type", "config", "stored"),
    [
        (
            "status_change",
            {"consecutive_failures": 3},
            {"on_status": ["error"], "consecutive_failures": 3},
        ),
        (
            "threshold",
            {"value": 1500},
            {"metric": "latency_ms", "operator": ">", "value": 1500.0},
        ),
        ("ssl_cert_expiry", {"days_thresholds": [7, 30]}, {"days_thresholds": [7, 30]}),
        ("no_data", {"missed_intervals": 5}, {"missed_intervals": 5}),
    ],
)
async def test_a_config_is_stored_in_the_form_evaluation_reads(
    db: AsyncSession,
    client: AsyncClient,
    trigger_type: str,
    config: dict,
    stored: dict,
) -> None:
    editor = await _as(db, "editor")

    resp = await client.post(
        ALERTS,
        json={
            "name": f"ok-{uuid4().hex[:6]}",
            "trigger_type": trigger_type,
            "trigger_config": config,
        },
        headers=editor,
    )

    assert resp.status_code == 201, resp.text
    assert api_body(resp)["trigger_config"] == stored


async def test_an_edited_config_is_held_to_the_alerts_trigger(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    alert_id = await _alert(db)  # status_change

    alone = await client.patch(
        f"{ALERTS}/{alert_id}",
        json={"trigger_config": {"consecutive_failures": "2"}},
        headers=editor,
    )
    type_without_config = await client.patch(
        f"{ALERTS}/{alert_id}", json={"trigger_type": "threshold"}, headers=editor
    )
    both = await client.patch(
        f"{ALERTS}/{alert_id}",
        json={"trigger_type": "threshold", "trigger_config": {"value": 900}},
        headers=editor,
    )

    assert (alone.status_code, type_without_config.status_code) == (422, 422)
    assert both.status_code == 200, both.text
    assert api_body(both)["trigger_config"]["value"] == 900.0


# ── Synthetic checks ─────────────────────────────────────────────────────────


async def test_a_global_alerts_check_list_is_refused_before_it_is_judged(
    db: AsyncSession, client: AsyncClient
) -> None:
    """A global alert takes no check list, whoever asks and whatever it maps."""
    token = await _as(db, "editor")
    synthetic = await _synthetic(db)
    alert_id = await _alert(db, is_global=True)
    db.add(make_alert_check_mapping(alert_id=alert_id, check_id=synthetic))
    await db.flush()

    r = await client.put(
        f"{ALERTS}/{alert_id}/checks", json={"check_ids": []}, headers=token
    )

    assert r.status_code == 422, r.text
    assert "takes no check list" in r.text


@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_only_an_admin_attaches_or_detaches_a_synthetic_check(
    db: AsyncSession, client: AsyncClient, role: str
) -> None:
    token = await _as(db, role)
    synthetic = await _synthetic(db)
    plain = await _check(db)
    alert_id = await _alert(db)
    db.add(make_alert_check_mapping(alert_id=alert_id, check_id=synthetic))
    await db.flush()

    detach = await client.put(
        f"{ALERTS}/{alert_id}/checks", json={"check_ids": []}, headers=token
    )
    create = await client.post(
        ALERTS,
        json={
            "name": f"s-{uuid4().hex[:6]}",
            "trigger_type": "status_change",
            "trigger_config": {},
            "check_ids": [str(synthetic)],
        },
        headers=token,
    )

    expected = 200 if role == "admin" else 403
    assert detach.status_code == expected, detach.text
    assert create.status_code == (201 if role == "admin" else 403), create.text
    if role == "editor":
        kept = await client.put(
            f"{ALERTS}/{alert_id}/checks",
            json={"check_ids": [str(synthetic), str(plain)]},
            headers=token,
        )
        assert kept.status_code == 200, kept.text
        assert api_body(kept) == {"added": 1, "removed": 0}


# ── Providers deleted elsewhere ──────────────────────────────────────────────


async def test_a_deleted_provider_drops_out_and_the_list_round_trips(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    live = make_notification_provider()
    gone = make_notification_provider()
    db.add_all([live, gone])
    await db.flush()
    live_id, gone_id = live.id, gone.id
    created = await client.post(
        ALERTS,
        json={
            "name": f"r-{uuid4().hex[:6]}",
            "trigger_type": "status_change",
            "trigger_config": {},
            "notification_provider_ids": [str(live_id), str(gone_id)],
        },
        headers=editor,
    )
    alert_id = api_body(created)["id"]
    await db.execute(
        update(NotificationProvider)
        .where(NotificationProvider.id == gone_id)
        .values(deleted_at=utc_now())
    )

    read = api_body(await client.get(f"{ALERTS}/{alert_id}", headers=editor))
    again = await client.put(
        f"{ALERTS}/{alert_id}/providers",
        json={"notification_provider_ids": read["notification_provider_ids"]},
        headers=editor,
    )

    assert read["notification_provider_ids"] == [str(live_id)]
    assert again.status_code == 200, again.text


# ── Edits ────────────────────────────────────────────────────────────────────


async def test_an_empty_filter_reads_as_all(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    off = await _alert(db, is_enabled=False)

    resp = await client.get(
        ALERTS,
        params={"is_enabled": "", "is_global": "", "per_page": 200},
        headers=viewer,
    )

    assert resp.status_code == 200, resp.text
    assert str(off) in {a["id"] for a in api_body(resp)["items"]}


async def test_whether_an_alert_is_global_is_fixed(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    alert_id = await _alert(db)

    resp = await client.patch(
        f"{ALERTS}/{alert_id}", json={"is_global": True}, headers=editor
    )

    assert resp.status_code == 422, resp.text


async def test_null_clears_a_field_but_never_a_required_one(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    alert_id = await _alert(
        db, resend_interval_minutes=30, max_resends=5, description="d"
    )

    cleared = await client.patch(
        f"{ALERTS}/{alert_id}",
        json={
            "resend_interval_minutes": None,
            "max_resends": None,
            "description": None,
        },
        headers=editor,
    )
    required = await client.patch(
        f"{ALERTS}/{alert_id}", json={"name": None}, headers=editor
    )

    body = api_body(cleared)
    assert (
        body["resend_interval_minutes"],
        body["max_resends"],
        body["description"],
    ) == (
        None,
        None,
        None,
    )
    assert required.status_code == 422, required.text


# ── Concurrent replacements ──────────────────────────────────────────────────


async def test_two_replacements_at_once_leave_one_mapping(
    worker_db, monkeypatch
) -> None:
    async with worker_db() as s:
        provider = make_notification_provider()
        alert = make_alert()
        s.add_all([provider, alert])
        await s.commit()
        provider_id, alert_id = provider.id, alert.id
    original = AlertCRUD.list_mapped_provider_ids
    raced = {"done": False}

    async def read_then_race(db, aid):
        rows = await original(db, aid)
        if not raced["done"]:
            raced["done"] = True
            async with worker_db() as other:
                await AlertCoreService.set_providers(other, alert_id, [provider_id])
                await other.commit()
        return rows

    monkeypatch.setattr(
        AlertCRUD, "list_mapped_provider_ids", staticmethod(read_then_race)
    )
    async with worker_db() as s:
        await AlertCoreService.set_providers(s, alert_id, [provider_id])
        await s.commit()

    async with worker_db() as s:
        count = await s.scalar(
            select(func.count())
            .select_from(AlertNotificationMapping)
            .where(AlertNotificationMapping.alert_id == alert_id)
        )
    assert count == 1


async def test_a_synthetic_check_attached_mid_replacement_is_not_detached_unjudged(
    worker_db, monkeypatch
) -> None:
    """An editor's replacement reads the list, an admin then attaches a
    synthetic check and commits: the editor's write removes only what it read
    and judged, so the synthetic check stays watched."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        synthetic = make_check(
            agent_id=agent.id,
            check_type="synthetic",
            target="https://a.example",
            script_code="await page.goto('https://a.example')",
        )
        plain = make_check(agent_id=agent.id)
        alert = make_alert()
        s.add_all([synthetic, plain, alert])
        await s.commit()
        synthetic_id, plain_id, alert_id = synthetic.id, plain.id, alert.id
    original = AlertCRUD.list_check_ids
    raced = {"done": False}

    async def read_then_attach(db, aid):
        rows = await original(db, aid)
        if not raced["done"]:
            raced["done"] = True
            async with worker_db() as admin:
                await AlertCoreService.add_check(admin, alert_id, synthetic_id)
                await admin.commit()
        return rows

    monkeypatch.setattr(AlertCRUD, "list_check_ids", staticmethod(read_then_attach))
    async with worker_db() as s:
        await AdminAlertCoreService.set_checks(
            s,
            alert_id,
            AdminAlertChecks(check_ids=[plain_id]),
            actor_is_admin=False,
        )
        await s.commit()

    async with worker_db() as s:
        mapped = set(
            await s.scalars(
                select(AlertCheckMapping.check_id).where(
                    AlertCheckMapping.alert_id == alert_id
                )
            )
        )
    assert raced["done"]
    assert mapped == {synthetic_id, plain_id}


async def test_a_replacement_reports_only_the_rows_it_changed(
    worker_db, monkeypatch
) -> None:
    """Another session attaches a check the replacement also adds, after the
    replacement read the list: one row stays, and it is not reported as added
    by both."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        plain = make_check(agent_id=agent.id)
        alert = make_alert()
        s.add_all([plain, alert])
        await s.commit()
        plain_id, alert_id = plain.id, alert.id
    original = AlertCRUD.list_check_ids
    raced = {"done": False}

    async def read_then_attach(db, aid):
        rows = await original(db, aid)
        if not raced["done"]:
            raced["done"] = True
            async with worker_db() as other:
                await AlertCoreService.add_check(other, alert_id, plain_id)
                await other.commit()
        return rows

    monkeypatch.setattr(AlertCRUD, "list_check_ids", staticmethod(read_then_attach))
    async with worker_db() as s:
        change = await AdminAlertCoreService.set_checks(
            s,
            alert_id,
            AdminAlertChecks(check_ids=[plain_id]),
            actor_is_admin=False,
        )
        await s.commit()

    assert raced["done"]
    assert (change.added, change.removed) == (0, 0)


@pytest.mark.parametrize("attach", [True, False], ids=["attach", "detach"])
async def test_a_judged_check_cannot_turn_synthetic_before_the_replacement_commits(
    worker_db, monkeypatch, attach: bool
) -> None:
    """An editor's replacement judges a plain check; until it commits, no one
    can make that check synthetic, so the editor never attaches or detaches a
    synthetic check."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        plain = make_check(agent_id=agent.id)
        alert = make_alert()
        s.add_all([plain, alert])
        await s.flush()
        if not attach:
            s.add(
                AlertCheckMapping(alert_id=alert.id, check_id=plain.id, is_enabled=True)
            )
        await s.commit()
        plain_id, alert_id = plain.id, alert.id
    original = AlertCRUD.replace_check_mappings
    retype: dict[str, bool] = {}

    async def retype_then_write(db, aid, current, wanted):
        async with worker_db() as admin:
            await admin.execute(text("SET LOCAL lock_timeout = '200ms'"))
            try:
                await admin.execute(
                    update(Check)
                    .where(Check.id == plain_id)
                    .values(
                        check_type="synthetic",
                        target="https://a.example",
                        script_code="await page.goto('https://a.example')",
                    )
                )
                await admin.commit()
                retype["landed"] = True
            except DBAPIError:
                await admin.rollback()
                retype["landed"] = False
        return await original(db, aid, current, wanted)

    monkeypatch.setattr(
        AlertCRUD, "replace_check_mappings", staticmethod(retype_then_write)
    )
    async with worker_db() as s:
        await AdminAlertCoreService.set_checks(
            s,
            alert_id,
            AdminAlertChecks(check_ids=[plain_id] if attach else []),
            actor_is_admin=False,
        )
        await s.commit()

    assert retype == {"landed": False}
    async with worker_db() as s:
        check = await s.get(Check, plain_id)
        mapped = set(
            await s.scalars(
                select(AlertCheckMapping.check_id).where(
                    AlertCheckMapping.alert_id == alert_id
                )
            )
        )
    assert check is not None
    assert check.check_type != "synthetic"
    assert mapped == ({plain_id} if attach else set())


async def _two_checks_and_an_alert(
    worker_db, *, mapped: bool
) -> tuple[UUID, UUID, UUID]:
    """Two plain checks, in id order, and an alert (mapped to the lower one)."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        low, high = sorted([uuid4(), uuid4()])
        s.add_all(
            [
                make_check(agent_id=agent.id, id=low),
                make_check(agent_id=agent.id, id=high),
            ]
        )
        alert = make_alert()
        s.add(alert)
        await s.flush()
        if mapped:
            s.add(AlertCheckMapping(alert_id=alert.id, check_id=low, is_enabled=True))
        await s.commit()
        return low, high, alert.id


async def _replace(worker_db, alert_id: UUID, check_ids: list[UUID]) -> None:
    async with worker_db() as s:
        await AdminAlertCoreService.set_checks(
            s,
            alert_id,
            AdminAlertChecks(check_ids=check_ids),
            actor_is_admin=False,
        )
        await s.commit()


async def test_a_replacement_does_not_wait_on_a_check_being_changed(
    worker_db,
) -> None:
    """A check another transaction holds for its own write is not waited for:
    the replacement answers at once that the check is busy, and changes
    nothing."""
    low, _, alert_id = await _two_checks_and_an_alert(worker_db, mapped=False)
    async with worker_db() as holder:
        await holder.execute(
            select(Check.id).where(Check.id == low).with_for_update(key_share=True)
        )
        started = time.monotonic()
        with pytest.raises(CheckBusyException):
            await _replace(worker_db, alert_id, [low])
        elapsed = time.monotonic() - started
        await holder.rollback()

    assert elapsed < 1.0, elapsed
    async with worker_db() as s:
        assert not (
            await s.scalars(
                select(AlertCheckMapping).where(AlertCheckMapping.alert_id == alert_id)
            )
        ).all()


async def test_a_replacement_and_a_bulk_modify_of_its_checks_never_deadlock(
    worker_db, monkeypatch
) -> None:
    """A bulk modify updates the checks in the order the user sent (high, then
    low) while a replacement names both: the modify completes, and the
    replacement either completes or is told the checks are busy."""
    low, high, alert_id = await _two_checks_and_an_alert(worker_db, mapped=False)
    original = CheckCoreService.update_check
    state: dict[str, asyncio.Task[None]] = {}

    async def update_then_replace(db, check_id, data, **kwargs):
        check = await original(db, check_id, data, **kwargs)
        if "replace" not in state:
            state["replace"] = asyncio.create_task(
                _replace(worker_db, alert_id, [low, high])
            )
            await asyncio.sleep(0.3)
        return check

    monkeypatch.setattr(
        CheckCoreService, "update_check", staticmethod(update_then_replace)
    )
    async with worker_db() as s:
        await s.execute(text("SET LOCAL lock_timeout = '4s'"))
        result = await CheckCoreService.bulk_modify(
            s, [high, low], CheckUpdate(interval_seconds=120), actor_is_admin=True
        )
        await s.commit()

    assert result["failure_count"] == 0, result
    # The replacement completes, or is told its checks are busy: never a
    # deadlock or a database error.
    with contextlib.suppress(CheckBusyException):
        await state["replace"]


async def test_a_check_delete_and_a_detach_of_it_never_deadlock(
    worker_db, monkeypatch
) -> None:
    """An editor's replacement judges a check (holding it) and an admin deletes
    that check before the editor writes: both complete."""
    low, _, alert_id = await _two_checks_and_an_alert(worker_db, mapped=True)
    original = AlertCRUD.replace_check_mappings
    state: dict[str, asyncio.Task[None]] = {}

    async def delete_low() -> None:
        async with worker_db() as s:
            await s.execute(text("SET LOCAL lock_timeout = '4s'"))
            await CheckCoreService.delete_check(s, low, actor_is_admin=True)
            await s.commit()

    async def delete_then_write(db, aid, current, wanted):
        state["delete"] = asyncio.create_task(delete_low())
        await asyncio.sleep(0.3)
        return await original(db, aid, current, wanted)

    monkeypatch.setattr(
        AlertCRUD, "replace_check_mappings", staticmethod(delete_then_write)
    )
    await _replace(worker_db, alert_id, [])
    await state["delete"]

    async with worker_db() as s:
        assert await s.get(Check, low) is None


@pytest.mark.parametrize(("length", "status"), [(500, 200), (501, 422)])
async def test_a_subject_its_column_cannot_hold_is_refused(
    db: AsyncSession, client: AsyncClient, length: int, status: int
) -> None:
    editor = await _as(db, "editor")
    alert = make_alert()
    db.add(alert)
    await db.flush()

    resp = await client.patch(
        f"{ALERTS}/{alert.id}", json={"custom_subject": "s" * length}, headers=editor
    )

    assert resp.status_code == status, resp.text


async def test_an_alert_stored_with_a_status_now_refused_is_read_and_renamed(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    config = {"on_status": ["success"], "consecutive_failures": 1}
    alert = make_alert(trigger_type="status_change", trigger_config=config)
    db.add(alert)
    await db.flush()

    renamed = await client.patch(
        f"{ALERTS}/{alert.id}", json={"name": "renamed"}, headers=editor
    )

    assert renamed.status_code == 200, renamed.text
    assert api_body(renamed)["trigger_config"] == config


async def test_a_filter_naming_no_agent_is_taken_and_covers_nothing(
    db: AsyncSession, client: AsyncClient
) -> None:
    """As a tag no check has: filters are matched against the checks as they are."""
    editor = await _as(db, "editor")
    resp = await client.post(
        ALERTS,
        json={
            "name": "nowhere",
            "trigger_type": "status_change",
            "trigger_config": {"check_filters": {"agent_ids": [str(uuid4())]}},
            "is_global": True,
        },
        headers=editor,
    )

    assert resp.status_code == 201, resp.text
    assert api_body(resp)["check_ids"] == []
