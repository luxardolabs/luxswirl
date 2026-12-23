"""The check forms show a global alert as the alert it is: one that watches the
check. Unticking it switches it off for that check alone, by every form, and an
alert the form never showed is left on."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.background.maintenance_handlers import bulk_check_create
from app.core.config import settings
from app.main import app
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_check,
    make_user,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HX = {"HX-Request": "true"}


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


@pytest_asyncio.fixture
async def agent(db: AsyncSession) -> Agent:
    row = make_agent(agent_name="edge-1")
    db.add(row)
    await db.flush()
    return row


async def _alert(db: AsyncSession, name: str, **fields: Any) -> Alert:
    row = make_alert(name=name, **{"is_global": True, **fields})
    db.add(row)
    await db.flush()
    return row


def _row(page: str, alert: Alert) -> str:
    """The form's row for the alert."""
    rows = [
        row
        for row in re.findall(r"<label.*?</label>", page, re.S)
        if f'value="{alert.id}"' in row
    ]
    assert len(rows) == 1
    return rows[0]


def _ticked(page: str, alert: Alert) -> bool:
    box = re.search(r'<input type="checkbox"[^>]*>', _row(page, alert), re.S)
    assert box is not None
    return " checked" in box.group()


def _posted(page: str, *, untick: tuple[Alert, ...] = ()) -> dict[str, list[str]]:
    """What the alert part of the form posts, as a browser would send it."""
    off = {str(alert.id) for alert in untick}
    boxes = re.findall(r'<input type="checkbox"[^>]*name="alert_ids"[^>]*>', page)
    return {
        "alert_ids": [
            value
            for box in boxes
            if " checked" in box
            and (value := re.findall(r'value="([^"]+)"', box)[0]) not in off
        ],
        "offered_global_ids": re.findall(
            r'name="offered_global_ids" value="([^"]+)"', page
        ),
    }


def _fields(agent: Agent, name: str, **fields: Any) -> dict[str, Any]:
    return {
        "agent_id": str(agent.id),
        "check_type": "ping",
        "display_name": name,
        "target": "127.0.0.1",
        "interval": "60",
        "timeout_seconds": "10",
        "retry_attempts": "0",
        "retry_interval_seconds": "30",
        "assignment_mode": "manual",
        **fields,
    }


async def _get(web: AsyncClient, url: str) -> str:
    response = await web.get(url, headers=HX)
    assert response.status_code == 200, response.text
    return response.text


async def _post(web: AsyncClient, url: str, data: dict[str, Any]) -> None:
    response = await web.post(url, data=data, headers=HX)
    assert response.status_code == 200, response.text


async def _covered(db: AsyncSession, name: str) -> set[UUID]:
    """The enabled alerts that cover the check of this name."""
    check = (
        await db.execute(select(Check).where(Check.display_name == name))
    ).scalar_one()
    pairs = await AlertCoverageCoreService.alerts_on_check(db, check)
    return {alert.id for alert, _ in pairs}


async def test_the_create_form_ticks_the_global_alerts_and_no_other(
    db: AsyncSession, web: AsyncClient
) -> None:
    everywhere = await _alert(db, "everywhere")
    own = await _alert(db, "own", is_global=False)

    page = await _get(web, "/checks/create-form")

    assert _ticked(page, everywhere)
    assert "Applies to every check" in _row(page, everywhere)
    assert not _ticked(page, own)
    assert "Applies" not in _row(page, own)


@pytest.mark.parametrize(
    ("filters", "said"),
    [
        ({"tags": ["prod", "web"]}, "every tag of prod, web"),
        ({"check_types": ["http", "tcp"]}, "type http or tcp"),
        ({"check_names": ["db-*"]}, "name like db-*"),
        ({"agent_ids": ["agent"]}, "on the agent it names"),
        (
            {"tags": ["<b>"], "check_names": ["a"]},
            "every tag of &lt;b&gt;; name like a",
        ),
        ({"tags": []}, None),
    ],
)
async def test_a_filtered_alert_says_when_it_applies(
    db: AsyncSession,
    web: AsyncClient,
    agent: Agent,
    filters: dict[str, Any],
    said: str | None,
) -> None:
    if "agent_ids" in filters:
        filters = {"agent_ids": [str(agent.id)]}
    alert = await _alert(
        db, "some", trigger_config={"consecutive_failures": 1, "check_filters": filters}
    )

    row = _row(await _get(web, "/checks/create-form"), alert)

    if said is None:
        assert "Applies to every check" in row
    else:
        assert f"Applies when the check matches its filters: {said}" in row


async def _source(db: AsyncSession, agent: Agent) -> Check:
    check = make_check(agent_id=agent.id, display_name="source", check_type="ping")
    db.add(check)
    await db.flush()
    return check


Open = Callable[[Check], tuple[str, str, str]]
_FORMS: dict[str, Open] = {
    # The form's page, where it posts, and the check it makes or changes.
    "create": lambda _: ("/checks/create-form", "/checks/create", "made"),
    "clone": lambda c: (f"/checks/{c.id}/clone-form", f"/checks/{c.id}/clone", "made"),
    "edit": lambda c: (f"/checks/{c.id}/edit-form", f"/checks/{c.id}/update", "source"),
}


@pytest.mark.parametrize("form", _FORMS)
async def test_unticking_a_global_alert_switches_it_off_for_that_check_alone(
    db: AsyncSession, web: AsyncClient, agent: Agent, form: str
) -> None:
    kept, unticked = await _alert(db, "kept"), await _alert(db, "unticked")
    source = await _source(db, agent)
    other = make_check(agent_id=agent.id, display_name="other", check_type="ping")
    db.add(other)
    await db.flush()
    page_url, post_url, name = _FORMS[form](source)
    page = await _get(web, page_url)
    assert _ticked(page, kept) and _ticked(page, unticked)
    # Made while the form was open: it was never offered, so never refused.
    since = await _alert(db, "since")

    await _post(web, post_url, _fields(agent, name) | _posted(page, untick=(unticked,)))

    assert await _covered(db, name) == {kept.id, since.id}
    assert await _covered(db, "other") == {kept.id, unticked.id, since.id}
    # The check's own form shows it unticked from then on.
    made = (
        await db.execute(select(Check).where(Check.display_name == name))
    ).scalar_one()
    page = await _get(web, f"/checks/{made.id}/edit-form")
    assert _ticked(page, kept) and not _ticked(page, unticked)


async def test_the_clone_form_shows_the_alert_off_where_the_source_has_it_off(
    db: AsyncSession, web: AsyncClient, agent: Agent
) -> None:
    alert = await _alert(db, "off")
    source = await _source(db, agent)
    db.add(
        make_alert_check_mapping(
            alert_id=alert.id, check_id=source.id, is_enabled=False
        )
    )
    await db.flush()

    page = await _get(web, f"/checks/{source.id}/clone-form")
    assert not _ticked(page, alert)
    await _post(
        web, f"/checks/{source.id}/clone", _fields(agent, "made") | _posted(page)
    )

    assert await _covered(db, "made") == set()


async def test_the_bulk_form_switches_an_unticked_alert_off_for_each_check(
    db: AsyncSession, web: AsyncClient, agent: Agent
) -> None:
    kept, unticked = await _alert(db, "kept"), await _alert(db, "unticked")
    page = await _get(web, "/checks/create-form")
    since = await _alert(db, "since")

    await _post(
        web,
        "/checks/create",
        _fields(
            agent,
            "",
            check_type="http-bulk",
            bulk_item_url=["http://192.0.2.1", "http://192.0.2.2"],
            bulk_item_name=["one", "two"],
        )
        | _posted(page, untick=(unticked,)),
    )
    job = (await db.execute(select(MaintenanceJob))).scalar_one()
    await bulk_check_create.handle(db, job)

    for name in ("one", "two"):
        assert await _covered(db, name) == {kept.id, since.id}


async def test_a_bulk_create_that_offers_no_alert_switches_none_off(
    db: AsyncSession, web: AsyncClient, agent: Agent
) -> None:
    """As the admin API asks, and as a job queued by the release before does."""
    alert = await _alert(db, "everywhere")
    await _post(
        web,
        "/checks/create",
        _fields(
            agent,
            "",
            check_type="http-bulk",
            bulk_item_url=["http://192.0.2.1"],
            bulk_item_name=["one"],
        ),
    )
    job = (await db.execute(select(MaintenanceJob))).scalar_one()
    job.params = {k: v for k, v in job.params.items() if not k.startswith("switched")}
    await bulk_check_create.handle(db, job)

    assert await _covered(db, "one") == {alert.id}
