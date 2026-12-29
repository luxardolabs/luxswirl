"""No route writes anything once what let its request in has ended.

Held over the route table, so a new route is held to it as it is added.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from _route_table import iter_routes
from app.core.rate_limit import limiter
from app.core.security import (
    get_current_user,
    get_current_user_web,
    get_optional_user,
)
from app.crud.session_crud import SessionCRUD
from app.db import get_db
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from fastapi.dependencies.models import Dependant
from fixtures.ended_sign_in import end_after_sign_in, signed_in_client, stored_state
from fixtures.mcp_wire import token_for
from fixtures.unjudged_commits import unjudged_commits
from sqlalchemy.ext.asyncio import AsyncSession

from route_smoke.test_every_route_is_requested import FORM_BODY, _fill, _phase

pytestmark = [pytest.mark.route_smoke, pytest.mark.integration]

# Web writes with no session to judge, and those that end their sign-in's transaction
# before they run, whose work is done in sessions of its own.
SIGNED_OUT = {"/login", "/setup"}
OWN_SESSION = {
    "/notification-providers/{provider_id}/test",
    "/alerting/outside-watch/call",
}


def _calls(dependant: Dependant) -> list[Any]:
    found = []
    for inner in dependant.dependencies:
        found += [inner.call, *_calls(inner)]
    return found


def _web_writes() -> dict[tuple[str, str], list[Any]]:
    """Every web route that is no GET, and what it depends on."""
    return {
        (method, path): _calls(route.dependant)
        for route, path in iter_routes(app.routes)
        for method in getattr(route, "methods", None) or ()
        if method not in ("GET", "HEAD", "OPTIONS") and not path.startswith("/api/")
        if hasattr(route, "dependant")
    }


def test_every_web_write_signs_in_on_the_session_it_writes_with() -> None:
    """So its commit is judged by the sign-in: one that signed in on another session
    would write with nothing to hold it to."""
    writes = _web_writes()
    assert len(writes) > 80

    unjudged = {
        path
        for (_, path), calls in writes.items()
        if get_db not in calls
        or not {get_current_user_web, get_current_user, get_optional_user} & set(calls)
    }

    assert unjudged == SIGNED_OUT | OWN_SESSION


async def test_no_web_write_outlives_its_session(
    smoke_world: dict[str, Any], db: AsyncSession
) -> None:
    """Every web route that writes, sent once on a session ended right after its
    sign-in check, and once more on a live one, which shows what it would have done."""
    ids = smoke_world["ids"]
    admin = UUID(ids["admin_id"])
    routes = sorted(
        (route for route in _web_writes() if route[1] not in SIGNED_OUT | OWN_SESSION),
        key=lambda route: (_phase(*route), route),
    )
    wrote, outlived = set(), {}

    async def ended() -> None:
        await SessionCRUD.delete_active_for_user(db, admin)

    for method, path in routes:
        for is_live in (False, True):
            limiter.reset()
            _, token = await AuthCoreService().create_session(db, admin)
            await db.flush()
            before = await stored_state(db)
            with pytest.MonkeyPatch.context() as patched:
                if not is_live:
                    end_after_sign_in(patched, ended)
                async with signed_in_client(token) as client:
                    answer = await client.request(
                        method, _fill(path, ids), data=FORM_BODY
                    )
            after = await stored_state(db)
            changed = sorted(name for name in after if after[name] != before.get(name))
            if is_live and changed:
                wrote.add(path)
            elif not is_live and (changed or answer.status_code == 500):
                outlived[f"{method} {path}"] = (answer.status_code, changed)

    assert outlived == {}
    # The sweep proves something only of a route whose request it can make.
    assert len(wrote) >= 30, sorted(wrote)


# What commits beside a request with nothing to judge: the token's last use, stamped as
# it lets the request in, and the record of the call, kept whatever became of it.
_OF_THE_SURFACE = ({"api_tokens"}, {"audit_api_calls"}, {"audit_mcp_tool_calls"})


async def test_what_a_request_commits_beside_its_own_transaction_is_judged(
    smoke_world: dict[str, Any], db: AsyncSession
) -> None:
    """Every web and admin API route that writes, sent once: a core service that commits
    in a session of its own does it for the request, and is held to what let that in."""
    ids = smoke_world["ids"]
    token = await token_for(db, UUID(ids["admin_id"]), ["*"])
    await db.flush()
    writes = {
        (method, path)
        for route, path in iter_routes(app.routes)
        for method in getattr(route, "methods", None) or ()
        if method not in ("GET", "HEAD", "OPTIONS")
        if not path.startswith("/api/") or path.startswith("/api/v1/admin/")
    }
    writes -= {route for route in writes if route[1] in SIGNED_OUT}
    assert len(writes) > 160

    unjudged: dict[str, list[set[str]]] = {}
    for method, path in sorted(writes, key=lambda route: (_phase(*route), route)):
        limiter.reset()
        is_api = path.startswith("/api/")
        # A sign-in for each: some end every one there is.
        _, cookie = await AuthCoreService().create_session(db, UUID(ids["admin_id"]))
        await db.flush()
        async with signed_in_client("" if is_api else cookie) as client:
            with unjudged_commits() as commits:
                await client.request(
                    method,
                    _fill(path, ids),
                    headers={"Authorization": f"Bearer {token}"} if is_api else {},
                    **{"json" if is_api else "data": FORM_BODY},
                )
        found = [tables for tables in commits if tables not in _OF_THE_SURFACE]
        if found:
            unjudged[f"{method} {path}"] = found

    # The run a request started, once it was let start: its row, then its outcome. A test
    # send and an outside call note how they went, when they have gone.
    run = [{"job_executions"}, {"job_executions", "job_configurations"}]
    sent = [{"notification_providers"}]
    assert unjudged == {
        "POST /scheduler/jobs/{job_key}/run": run,
        "POST /api/v1/admin/scheduler/jobs/{job_key}/run": run,
        "POST /notification-providers/{provider_id}/test": sent,
        "POST /api/v1/admin/notification-providers/{provider_id}/test": sent,
    }
