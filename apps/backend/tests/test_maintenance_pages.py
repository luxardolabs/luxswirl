"""The Maintenance page and its form, what the pages say of a check a window covers, and
the status pages, which say of one only what it is marked to."""

from __future__ import annotations

import html
import re
from datetime import timedelta
from typing import Any

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.crud.maintenance_window_crud import MaintenanceWindowCRUD
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import Weekday
from app.models.maintenance_window_model import MaintenanceWindow
from app.models.status_page_model import StatusPage
from app.services.core.check_core_service import CheckCoreService
from app.services.core.maintenance_cover_core_service import schedule_of
from app.services.views.status_pages_view_service import public_renders
from fixtures.alert_scene import make_scene
from fixtures.factories import make_agent, make_check
from fixtures.maintenance import open_window
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PAGE = "/maintenance-windows"
SECRETS = ("Rack 9 swap", "rack-9", "db-primary", "agent-basement")


async def _check(db: AsyncSession, **over: Any) -> Check:
    agent = make_agent(agent_name="agent-basement", tags=["rack-9"])
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="db-primary", **over)
    db.add(check)
    await db.flush()
    return check


def _fields(page: str) -> dict[str, list[str]]:
    """What the form would post, as a browser reads it: the fields of a disabled
    fieldset left out, and a field that belongs to no form."""
    page = re.sub(r"<fieldset[^>]*\bdisabled>.*?</fieldset>", "", page, flags=re.DOTALL)
    found: dict[str, list[str]] = {}
    for tag in re.findall(r"<input\b[^>]*>", page):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if "name" not in attrs or attrs.get("form") == "":
            continue
        ticks = attrs["type"] in ("checkbox", "radio")
        if ticks and not re.search(r"\schecked\b", tag):
            continue
        found.setdefault(attrs["name"], []).append(
            html.unescape(attrs.get("value", ""))
        )
    for name, options in re.findall(
        r'<select\b[^>]*\sname="([^"]+)".*?>(.*?)</select>', page, re.DOTALL
    ):
        chosen = re.search(r'value="([^"]*)"\s+selected', options)
        assert chosen is not None
        found[name] = [chosen[1]]
    return found


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
async def test_the_page_offers_what_a_role_may_do(db: AsyncSession, role: str) -> None:
    window = await open_window(db, tags=["rack-9"], name="Rack 9 swap")
    path = f"{PAGE}/{window.id}"
    async with web_client_as(db, role) as client:
        page = await client.get(PAGE)
        assert page.status_code == 200, page.text[:500]
        assert "Rack 9 swap" in page.text
        assert "Open now" in page.text
        offered = [
            f"{PAGE}/new" in page.text,
            f"{path}/edit" in page.text,
            f"{path}/end" in page.text,
            f"'{path}'" in page.text or f'"{path}"' in page.text,
        ]
        assert offered == [role != "viewer"] * 4
        statuses = {
            (await client.get(f"{PAGE}/new")).status_code,
            (await client.get(f"{path}/edit")).status_code,
            (await client.post(f"{path}/end")).status_code,
            (await client.delete(path)).status_code,
        }
    left = await db.scalar(select(MaintenanceWindow.id))
    if role == "viewer":
        assert 200 not in statuses
        assert left == window.id
    else:
        assert statuses == {200}
        assert left is None


async def test_the_list_says_when_and_what_each_window_covers(
    db: AsyncSession,
) -> None:
    check = await _check(db)
    db.add(make_check(agent_id=check.agent_id, depends_on_check_id=check.id))
    await db.flush()
    await open_window(
        db,
        checks=[check.id],
        since=-60,
        left=120,
        name="Rack 9 swap",
        include_dependents=True,
        show_on_status_pages=True,
        public_text="Work on the database",
    )
    async with web_client_as(db, "editor") as client:
        planned = (await client.get(PAGE, params={"state": "upcoming"})).text
        other = (await client.get(PAGE, params={"state": "over"})).text
    assert re.search(r'value="upcoming"\s+selected', planned)
    assert "2 checks" in planned and "with what depends on them" in planned
    assert "On status pages" in planned
    assert "Until" not in planned and "End now" not in planned
    assert "Rack 9 swap" not in other and "No window like this" in other


@pytest.mark.parametrize("agents", [8, 9])
async def test_a_long_list_to_tick_can_be_searched(
    db: AsyncSession, agents: int
) -> None:
    db.add_all(make_agent() for _ in range(agents))
    await db.flush()
    async with web_client_as(db, "editor") as client:
        form = (await client.get(f"{PAGE}/new")).text
    assert ("maintenance-find-agent_ids" in form) is (agents > 8)
    # What is typed there narrows the list, and is not saved.
    assert [name for name in _fields(form) if name.startswith("find")] == []


async def test_a_window_is_made_from_the_form(db: AsyncSession) -> None:
    check = await _check(db, tags=["web"])
    async with web_client_as(db, "editor") as client:
        form = _fields((await client.get(f"{PAGE}/new")).text)
        assert form["kind"] == ["once"]
        form |= {
            "name": ["Tonight"],
            "time_zone": ["Europe/London"],
            "starts_at": ["2027-07-01T22:00"],
            "ends_at": ["2027-07-02T02:00"],
            "tags": ["web"],
            "check_ids": [str(check.id)],
        }
        saved = await client.post(PAGE, data=form)
        assert saved.status_code == 200, saved.text
        assert "It covers 1 check" in saved.headers["HX-Trigger"]
    window = await db.scalar(select(MaintenanceWindow))
    assert window is not None
    assert window.starts_at is not None
    assert window.starts_at.isoformat() == "2027-07-01T21:00:00+00:00"
    assert window.created_by


@pytest.mark.parametrize("weekly", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
async def test_an_edit_saved_untouched_changes_nothing(
    db: AsyncSession, weekly: bool, enabled: bool
) -> None:
    check = await _check(db, enabled=enabled)
    over: dict[str, Any] = {"time_zone": "Asia/Tokyo", "public_text": "Soon"}
    if weekly:
        over |= {
            "kind": "weekly",
            "starts_at": None,
            "ends_at": None,
            "days": ["monday", "friday"],
            "start_time": "23:15",
            "duration_minutes": 95,
            "ended_at": utc_now(),
        }
    window = await open_window(
        db,
        checks=[check.id],
        agents=[check.agent_id],
        tags=["a tag nobody has"],
        include_dependents=True,
        show_on_status_pages=True,
        **over,
    )
    kept = {
        column.key: getattr(window, column.key)
        for column in MaintenanceWindow.__table__.columns
        if column.key != "updated_at"
    }
    check_id = check.id
    async with web_client_as(db, "editor") as client:
        form = _fields((await client.get(f"{PAGE}/{window.id}/edit")).text)
        saved = await client.post(f"{PAGE}/{window.id}", data=form)
        assert saved.status_code == 200, saved.text
    db.expire_all()
    named = await MaintenanceWindowCRUD.named_checks(db, [kept["id"]])
    assert named == {kept["id"]: {check_id}}
    stored = await db.get(MaintenanceWindow, kept["id"])
    assert {name: getattr(stored, name) for name in kept} == kept


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"ends_at": [""]}, "ends"),
        ({"ends_at": ["tomorrow"]}, "date"),
        ({"tags": []}, "covers"),
        ({"time_zone": ["Mars/Base"]}, "time zone"),
        ({"kind": ["weekly"]}, "how long"),
        ({"show_on_status_pages": ["true"]}, "public_text"),
    ],
)
async def test_what_the_form_cannot_take_is_said_and_the_form_stays(
    db: AsyncSession, change: dict[str, list[str]], says: str
) -> None:
    async with web_client_as(db, "editor") as client:
        form = _fields((await client.get(f"{PAGE}/new")).text)
        form |= {"name": ["x"], "tags": ["web"], **change}
        refused = await client.post(PAGE, data=form)
    assert refused.status_code == 422
    assert says in refused.headers["HX-Trigger"]
    assert refused.headers["HX-Reswap"] == "none"


@pytest.mark.parametrize("covered", ["check", "agent", "part", "none"])
async def test_the_dashboard_and_the_panel_say_so(
    db: AsyncSession, covered: str
) -> None:
    check = await _check(db)
    if covered == "part":
        other = make_agent()
        db.add(other)
        check.assignment_mode = "replicate"
        agent = await db.get(Agent, check.agent_id)
        assert agent is not None
        check.agent_selector = {"agent_ids": [agent.agent_name, other.agent_name]}
        await db.flush()
    if covered == "check":
        await open_window(db, checks=[check.id], name="Rack 9 swap")
    elif covered in ("agent", "part"):
        await open_window(db, agents=[check.agent_id], name="Rack 9 swap")
    async with web_client_as(db, "viewer") as client:
        pages = [
            (await client.get("/dashboard")).text,
            (await client.get(f"/check/{check.id}?hours=4")).text,
        ]
    says = {"check": "In maintenance</span>", "part": "In maintenance on some agents"}
    for page in pages:
        assert ("Rack 9 swap, until" in page) is (covered != "none")
        if covered in says:
            assert says[covered] in page


@pytest.mark.parametrize("weekly", [False, True])
@pytest.mark.parametrize("meanwhile", ["ended", "changed", "nothing"])
async def test_a_form_opened_before_the_window_was_ended_or_changed_saves_nothing(
    db: AsyncSession, weekly: bool, meanwhile: str
) -> None:
    now = utc_now()
    every_day = {
        "kind": "weekly",
        "starts_at": None,
        "ends_at": None,
        "days": [day.value for day in Weekday],
        "start_time": f"{now - timedelta(minutes=30):%H:%M}",
        "duration_minutes": 120,
    }
    window = await open_window(
        db, tags=["rack-9"], name="Rack 9 swap", **(every_day if weekly else {})
    )
    path = f"{PAGE}/{window.id}"
    async with web_client_as(db, "editor") as client:
        form = _fields((await client.get(f"{path}/edit")).text)
        if meanwhile == "ended":
            assert (await client.post(f"{path}/end")).status_code == 200
        elif meanwhile == "changed":
            other = _fields((await client.get(f"{path}/edit")).text)
            other["name"] = ["Rack 9 and 10"]
            assert (await client.post(path, data=other)).status_code == 200
        form["public_text"] = ["Work"]
        later = (
            {"start_time": ["23:59"]} if weekly else {"ends_at": ["2027-01-20T10:00"]}
        )
        saved = await client.post(path, data=form | later)
    await db.refresh(window)
    if meanwhile == "nothing":
        assert saved.status_code == 200, saved.text
        assert window.public_text == "Work"
        return
    assert "Open the form again" in saved.headers["HX-Trigger"]
    assert window.public_text is None
    if meanwhile == "ended":
        assert schedule_of(window).open_at(utc_now()) is None
    else:
        assert window.name == "Rack 9 and 10"


@pytest.mark.parametrize("deleted", [False, True])
async def test_a_form_opened_before_a_named_check_was_deleted(
    db: AsyncSession, deleted: bool
) -> None:
    scene = await make_scene(db)
    gone = await make_scene(db)
    window = await open_window(db, checks=[scene.check.id, gone.check.id])
    path = f"/maintenance-windows/{window.id}"
    async with web_client_as(db, "editor") as client:
        fields = _fields((await client.get(f"{path}/edit")).text)
        if deleted:
            await CheckCoreService.delete_check(db, gone.check.id, actor_is_admin=True)
        fields["name"] = ["renamed"]
        answer = await client.post(path, data=fields)
    assert answer.status_code < 300, (answer.text, dict(answer.headers))


async def test_a_save_with_no_version_is_refused(db: AsyncSession) -> None:
    window = await open_window(db, tags=["rack-9"])
    path = f"{PAGE}/{window.id}"
    async with web_client_as(db, "editor") as client:
        form = _fields((await client.get(f"{path}/edit")).text)
        form.pop("version", None)
        saved = await client.post(path, data=form | {"name": ["Other"]})
    await db.refresh(window)
    assert saved.status_code != 200
    assert window.name == "patch night"


# ── Status pages ─────────────────────────────────────────────────────────────


async def _status_page(db: AsyncSession, *checks: Check) -> str:
    page = StatusPage(
        name="Services",
        slug="services",
        is_public=True,
        items=[
            {"type": "group", "name": "Core", "order": 0, "checks": [str(c.id)]}
            for c in checks
        ],
    )
    db.add(page)
    await db.flush()
    return f"/status/{page.slug}"


async def _read(path: str) -> str:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as anyone:
        answer = await anyone.get(path)
        assert answer.status_code == 200
        return answer.text


async def test_a_status_page_says_what_a_window_is_marked_to_and_no_more(
    db: AsyncSession,
) -> None:
    hidden = await _check(db)
    agent = make_agent()
    db.add(agent)
    await db.flush()
    shown = make_check(
        agent_id=agent.id, display_name="Website", depends_on_check_id=hidden.id
    )
    db.add(shown)
    await db.flush()
    path = await _status_page(db, shown)
    public_renders.clear()
    window = await open_window(
        db, tags=["rack-9"], name="Rack 9 swap", include_dependents=True
    )
    page = await _read(path)
    assert "Maintenance in progress" not in page

    window.show_on_status_pages = True
    window.public_text = "We are <b>upgrading</b> storage"
    window.updated_at = utc_now()
    await db.flush()
    page = await _read(path)
    assert "Maintenance in progress" in page
    assert "We are &lt;b&gt;upgrading&lt;/b&gt; storage" in page
    assert [secret for secret in SECRETS if secret in page] == []

    # Unmarked, it is gone at once: no kept render says it.
    window.show_on_status_pages = False
    window.updated_at = utc_now()
    await db.flush()
    assert "storage" not in await _read(path)


@pytest.mark.parametrize(
    ("opens_in", "covers", "said"),
    [(3 * 24 * 60, True, True), (9 * 24 * 60, True, False), (10, False, False)],
)
async def test_planned_work_is_announced_a_week_before_where_it_matters(
    db: AsyncSession, opens_in: int, covers: bool, said: bool
) -> None:
    check = await _check(db)
    path = await _status_page(db, check)
    public_renders.clear()
    now = utc_now()
    await open_window(
        db,
        **({"checks": [check.id]} if covers else {"tags": ["elsewhere"]}),
        starts_at=now + timedelta(minutes=opens_in),
        ends_at=now + timedelta(minutes=opens_in + 60),
        show_on_status_pages=True,
        public_text="Planned work",
    )
    page = await _read(path)
    assert ("Planned maintenance" in page) is said


async def test_a_window_in_a_time_zone_gone_from_the_server_is_shown(
    db: AsyncSession,
) -> None:
    window = await open_window(
        db,
        tags=["web"],
        kind="weekly",
        starts_at=None,
        ends_at=None,
        days=["monday"],
        start_time="22:00",
        duration_minutes=60,
        time_zone="US/Gone",
    )
    async with web_client_as(db, "editor") as client:
        assert "does not know its time zone" in (await client.get(PAGE)).text
        form = await client.get(f"{PAGE}/{window.id}/edit")
        assert form.status_code == 200
        refused = await client.post(f"{PAGE}/{window.id}", data=_fields(form.text))
        assert "time zone" in refused.headers["HX-Trigger"]
