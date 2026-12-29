"""No web route writes anything once the session that let its request in has ended.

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
