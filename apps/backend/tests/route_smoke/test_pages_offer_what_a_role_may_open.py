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
from html import unescape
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
from app.services.core.auth_core_service import AuthCoreService
from app.web.deps import require_editor_in_own_session
from fastapi.dependencies.models import Dependant
from fixtures.factories import make_agent, make_user

pytestmark = [pytest.mark.route_smoke, pytest.mark.integration]

RANK = {"viewer": 0, "editor": 1, "admin": 2}
NEEDS = {
    get_current_user_web: "viewer",
    require_editor_web: "editor",
    require_editor_in_own_session: "editor",
    require_admin_web: "admin",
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
        }
    ],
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
# What a tag names, and the method the browser sends it with.
_OFFER = re.compile(
    r'\b(hx-get|hx-post|hx-put|hx-patch|hx-delete|href|data-ajax-url)="([^"]+)"'
)
_TAG = re.compile(r"<(?:a|button|form|div|tr|input|select|span|label)\b[^>]*>", re.S)
_METHOD = re.compile(r'\bdata-ajax-method="([^"]+)"')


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


def _offers(markup: str) -> Iterator[tuple[str, str]]:
    for tag in _TAG.findall(markup):
        for name, value in _OFFER.findall(tag):
            url = unescape(value)
            if not url.startswith("/") or url.startswith("//"):
                continue
            method = "GET"
            if name == "data-ajax-url":
                named = _METHOD.search(tag)
                method = named[1].upper() if named else "GET"
            elif name.startswith("hx-"):
                method = name[3:].upper()
            yield method, url


@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_every_link_a_page_offers_is_one_the_role_may_use(
    smoke_world: dict[str, Any], role: str
) -> None:
    async with AsyncSessionLocal() as db:
        user = make_user(role=role)
        keyed = make_agent(agent_name="keyed", api_key_hash="not-a-real-hash")
        waiting_for_approval = make_agent(
            agent_name="pending", approval_status="pending"
        )
        db.add_all([user, keyed, waiting_for_approval])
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
    seen: set[str] = set()
    waiting = [app.url_path_for("dashboard.index")]
    while waiting:
        url = waiting.pop()
        path = url.partition("?")[0]
        if path in seen or path.startswith(("/static/", "/logout")):
            continue
        seen.add(path)
        limiter.reset()
        page = await client.get(url, headers=cookie)
        if "text/html" not in page.headers.get("content-type", ""):
            continue
        for method, offered in _offers(page.text):
            target = offered.partition("?")[0]
            if RANK[_needed(method, target)] > RANK[role]:
                refused.add(f"{path} offers {method} {_named(target)}")
            elif method == "GET":
                waiting.append(offered)

    # The walk reached the pages it is about, not a sign-in page.
    assert {"/dashboard", "/agents", "/jobs", "/status-pages", "/profile"} <= seen
    assert not refused, "\n".join(sorted(refused))


def _named(path: str) -> str:
    return re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "{id}", path)
