"""No page offers a signed-in person a link or a button their role may not use.

A refused click does not say no on the page: htmx is told to move the whole page
to the dashboard, so the person loses their place. So every page a role can open
is walked from the dashboard, following the links and panels it offers, and each
address it names is looked up in the route table: the role it needs is the web
dependency that route declares.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from html.parser import HTMLParser
from typing import Any

import pytest
from _route_table import iter_routes
from app.core.config import settings
from app.core.rate_limit import limiter
from app.core.security import (
    get_current_user_web,
    require_admin_web,
    require_editor_web,
)
from app.db.database import AsyncSessionLocal
from app.main import app
from app.models.job_model import Job
from app.models.status_page_model import StatusPage
from app.services.core.auth_core_service import AuthCoreService
from app.web.deps import (
    require_admin_in_own_session,
    require_editor_in_own_session,
)
from fastapi.dependencies.models import Dependant
from fixtures.factories import make_agent, make_check, make_user
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.route_smoke, pytest.mark.integration]

RANK = {"viewer": 0, "editor": 1, "admin": 2}
NEEDS = {
    get_current_user_web: "viewer",
    require_editor_web: "editor",
    require_editor_in_own_session: "editor",
    require_admin_web: "admin",
    require_admin_in_own_session: "admin",
}
# Finished jobs whose panels offer to make checks, and to scan, from what they found.
SCAN_PARAMS = {
    "subnet": "192.168.7.0/28",
    "timeout": 10,
    "max_concurrent": 10,
    "ports": [22, 80],
}
DISCOVER_RESULT = {
    "hostname": "agent-host",
    "default_gateway": "192.168.1.1",
    "interfaces": [
        {
            "name": "eth0",
            "ip": "192.168.1.100",
            "netmask": "255.255.255.0",
            "cidr": "192.168.1.0/24",
            "prefix_length": 24,
            "is_up": True,
            "suggested_scan": "192.168.1.0/24",
        }
    ],
    "inferred_network": "192.168.1.0/24",
    "suggested_scan": "192.168.1.0/24",
    "total_interfaces": 1,
    "is_containerized": False,
    "arp_neighbors": [],
    "duration_seconds": 0.1,
}
SCAN_RESULT = {
    "discovered_hosts": [
        {"ip": "192.168.7.10", "hostname": None, "open_ports": [22, 80, 5432]},
    ],
}


class _Offers(HTMLParser):
    """The addresses on this site that a page's tags name, each with the method the
    browser sends it with."""

    def __init__(self) -> None:
        super().__init__()
        self.found: set[tuple[str, str]] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        named = {name: value or "" for name, value in attrs}
        for method in ("get", "post", "put", "patch", "delete"):
            self._add(method, named.get(f"hx-{method}", ""))
        self._add(named.get("data-ajax-method", "get"), named.get("data-ajax-url", ""))
        if tag == "a":
            self._add("get", named.get("href", ""))
        if tag == "form":
            self._add(named.get("method", "get"), named.get("action", ""))

    def _add(self, method: str, url: str) -> None:
        if url.startswith("/") and not url.startswith("//"):
            self.found.add((method.upper(), url))


def _offers(markup: str) -> set[tuple[str, str]]:
    reader = _Offers()
    reader.feed(markup)
    return reader.found


def _calls(dependant: Dependant) -> Iterator[Any]:
    for inner in dependant.dependencies:
        yield inner.call
        yield from _calls(inner)


def _needed(method: str, path: str) -> str:
    """The role the route behind this address needs ("viewer" for any signed-in user)."""
    for route, full in iter_routes(app.routes):
        pattern = re.sub(r"\{[^}]+\}", "[^/]+", full)
        if method in (getattr(route, "methods", None) or ()) and re.fullmatch(
            pattern, path
        ):
            roles = [NEEDS[c] for c in _calls(route.dependant) if c in NEEDS]
            return max(roles, key=RANK.__getitem__, default="viewer")
    return "viewer"


@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_every_link_a_page_offers_is_one_the_role_may_use(
    smoke_world: dict[str, Any], role: str
) -> None:
    async with AsyncSessionLocal() as db:
        user = make_user(role=role)
        keyed = make_agent(agent_name="keyed", api_key_hash="not-a-real-hash")
        others = [
            make_agent(agent_name=status, approval_status=status)
            for status in ("pending", "paused", "disabled", "archived", "rejected")
        ]
        db.add_all([user, keyed, *others])
        await db.flush()
        db.add_all(
            [
                Job(
                    job_type=job_type,
                    status="completed",
                    priority=0,
                    agent_id=keyed.id,
                    params=params,
                    result=result,
                )
                for job_type, params, result in (
                    ("network_scan", SCAN_PARAMS, SCAN_RESULT),
                    ("network_discover", {"timeout": 5, "retries": 1}, DISCOVER_RESULT),
                )
            ]
        )
        await db.flush()
        _, token = await AuthCoreService().create_session(db, user.id)
        await db.commit()
    client = smoke_world["client"]
    client.cookies.clear()
    cookie = {"Cookie": f"{settings.security.session_cookie_name}={token}"}

    refused: set[str] = set()
    broken: set[str] = set()
    seen: set[str] = set()
    # The agents a list leaves out until asked are drawn with buttons of their own.
    waiting = ["/dashboard", "/agents?archived=true", "/agents?rejected=true"]
    while waiting:
        url = waiting.pop()
        path = url.partition("?")[0]
        if url in seen or path.startswith(("/static/", "/logout")):
            continue
        seen.add(url)
        limiter.reset()
        page = await client.get(url, headers=cookie)
        if page.status_code >= 300:
            broken.add(f"{_named(url)} answered {page.status_code}")
        if "text/html" not in page.headers.get("content-type", ""):
            continue
        for method, offered in _offers(page.text):
            target = offered.partition("?")[0]
            if RANK[_needed(method, target)] > RANK[role]:
                refused.add(f"{_named(path)} offers {method} {_named(target)}")
            elif method == "GET":
                waiting.append(offered)

    # The walk reached the pages it is about, not a sign-in page.
    reached = {url.partition("?")[0] for url in seen}
    assert {"/dashboard", "/agents", "/jobs", "/status-pages", "/profile"} <= reached
    assert not broken, "\n".join(sorted(broken))
    assert not refused, "\n".join(sorted(refused))


def _named(path: str) -> str:
    return re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "{id}", path)


@pytest.mark.parametrize(
    ("role", "check_type", "offered"),
    [
        ("viewer", "ping", False),
        ("editor", "ping", True),
        ("editor", "synthetic", False),
        ("admin", "synthetic", True),
    ],
)
@pytest.mark.parametrize("has_dependent", [False, True])
async def test_a_checks_panel_offers_its_actions_to_who_may_take_them(
    db: AsyncSession, role: str, check_type: str, offered: bool, has_dependent: bool
) -> None:
    """The routes take an editor, and core refuses one a synthetic check. What depends
    on a check is any editor's, whatever its type: core judges the dependents."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type=check_type)
    db.add(check)
    await db.flush()
    if has_dependent:
        db.add(make_check(agent_id=agent.id, depends_on_check_id=check.id))
        await db.flush()
    async with web_client_as(db, role) as client:
        panel = await client.get(f"/check/{check.id}")
        assert panel.status_code == 200
        acts = [
            url
            for _, url in _offers(panel.text)
            if url.startswith(f"/checks/{check.id}")
        ]
        dependents = f"/checks/{check.id}/dependents"
        links = dependents in acts
        acts = [url for url in acts if url != dependents]
        toggled = await client.post(f"/checks/{check.id}/toggle")

    assert bool(acts) is offered, acts
    assert links is (role != "viewer")
    assert (toggled.status_code == 200) is offered


async def test_a_viewer_is_sent_from_the_status_page_editor(db: AsyncSession) -> None:
    page = StatusPage(name="Laid out", slug="laid-out", is_public=False, items=[])
    db.add(page)
    await db.flush()
    async with web_client_as(db, "viewer") as client:
        answer = await client.get(f"/status-pages/{page.id}/manage")
    assert answer.headers["HX-Redirect"] == "/?error=editor_required"


async def test_an_admin_keeps_their_links_on_an_error_page(db: AsyncSession) -> None:
    async with web_client_as(db, "admin") as client:
        del client.headers["HX-Request"]
        gone = await client.get("/no-such-page", headers={"Accept": "text/html"})
    assert gone.status_code == 404
    assert {("GET", "/settings"), ("GET", "/scheduler")} <= _offers(gone.text)


@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_the_check_form_offers_what_its_reader_may_make(
    db: AsyncSession, role: str
) -> None:
    """With no alert yet, as on a new install, it says where to make one: an admin's page."""
    async with web_client_as(db, role) as client:
        form = await client.get("/checks/create-form")
    assert "No alerts configured yet" in form.text
    admins = role == "admin"
    assert (("GET", "/settings/alerts") in _offers(form.text)) is admins
    assert ('<option value="synthetic"' in form.text) is admins


@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_the_dependents_panel_lists_what_its_reader_may_link(
    db: AsyncSession, role: str
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    parent = make_check(agent_id=agent.id)
    db.add(parent)
    await db.flush()
    plain = make_check(agent_id=agent.id)
    script = make_check(
        agent_id=agent.id, check_type="synthetic", depends_on_check_id=parent.id
    )
    db.add_all([plain, script])
    await db.flush()
    async with web_client_as(db, role) as client:
        panel = await client.get(f"/checks/{parent.id}/dependents")
        saved = await client.post(
            f"/checks/{parent.id}/dependents",
            data={
                "dependent_ids": [str(plain.id)],
                "shown_dependent_ids": re.findall(
                    r'name="shown_dependent_ids" value="([^"]+)"', panel.text
                ),
            },
        )
    assert str(plain.id) in panel.text
    assert (str(script.id) in panel.text) is (role == "admin")
    # What an editor is not shown is said, and a save leaves it as it is.
    assert ("Not listed here, and kept: 1" in panel.text) is (role == "editor")
    assert saved.status_code == 200
    await db.refresh(script)
    assert (script.depends_on_check_id == parent.id) is (role == "editor")


@pytest.mark.parametrize("form", ["edit-form", "clone-form"])
@pytest.mark.parametrize("check_type", ["ping", "synthetic"])
@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_a_checks_form_lists_its_own_type_and_those_its_reader_may_make(
    db: AsyncSession, role: str, check_type: str, form: str
) -> None:
    """A type left out of the list would be posted as the first one listed."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type=check_type)
    db.add(check)
    await db.flush()
    async with web_client_as(db, role) as client:
        drawn = await client.get(f"/checks/{check.id}/{form}")
    assert drawn.status_code == 200
    assert f'<option value="{check_type}" selected>' in drawn.text
    lists_synthetic = '<option value="synthetic"' in drawn.text
    assert lists_synthetic is (role == "admin" or check_type == "synthetic")


async def test_the_walks_discover_job_draws_both_scan_buttons(db: AsyncSession) -> None:
    """The walk judges a gate only when what it gates is drawn."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    job = Job(
        job_type="network_discover",
        status="completed",
        priority=0,
        agent_id=agent.id,
        params={"timeout": 5, "retries": 1},
        result=DISCOVER_RESULT,
    )
    db.add(job)
    await db.flush()
    async with web_client_as(db, "admin") as client:
        panel = await client.get(f"/jobs/{job.id}/detail")
    assert "Scan This Network" in panel.text
    assert 'title="Scan 192.168.1.0/24"' in panel.text
