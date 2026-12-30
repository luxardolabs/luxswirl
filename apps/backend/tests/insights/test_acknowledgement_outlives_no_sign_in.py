"""Somebody says that they are on an outage, or that nobody is, with a sign-in that ends
before that is committed: nothing is written, by the page, the admin API or MCP."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.crud.outage_acknowledgement_crud import OutageAcknowledgementCRUD
from app.crud.session_crud import SessionCRUD
from app.models.api_token_model import ApiToken
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from app.services.core.auth_core_service import AuthCoreService
from fixtures.ended_sign_in import signed_in_client
from fixtures.factories import setup_agent_with_check
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.outages import MINUTE, outage
from sqlalchemy import func, select, update

pytestmark = pytest.mark.integration

SURFACES = ["page", "api", "mcp"]


@pytest.fixture(autouse=True)
def signed_in_only(monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _send(
    surface: str, sign_in: str, check_id: UUID, began: datetime, *, is_on_it: bool
) -> tuple[bool, str]:
    """Say so; whether it was refused as signed out, and the answer."""
    started_at = began.isoformat()
    if surface == "mcp":
        tool = "acknowledge_outage" if is_on_it else "withdraw_outage_acknowledgement"
        async with mcp_http() as http:
            return await McpCaller(http, sign_in).call(
                tool, check_id=str(check_id), started_at=started_at
            )
    is_page = surface == "page"
    path = (
        f"/outages/{check_id}/acknowledgement"
        if is_page
        else f"/api/v1/admin/checks/{check_id}/outages/acknowledgement"
    )
    sent: dict[str, Any] = {"started_at": started_at}
    async with signed_in_client(sign_in if is_page else "") as client:
        answer = await client.request(
            "POST" if is_on_it else "DELETE",
            path,
            headers={"HX-Request": "true"}
            if is_page
            else {"Authorization": f"Bearer {sign_in}"},
            **{("data" if is_page else "json") if is_on_it else "params": sent},
        )
    said = f"{answer.status_code} {answer.headers} {answer.text}"
    refused = "HX-Redirect" in answer.headers if is_page else answer.status_code == 401
    return refused, said


@pytest.mark.parametrize("is_ended", [False, True], ids=["live", "ended"])
@pytest.mark.parametrize("is_on_it", [True, False], ids=["on_it", "nobody_is"])
@pytest.mark.parametrize("surface", SURFACES)
async def test_an_acknowledgement_is_held_to_its_sign_in(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
    is_on_it: bool,
    is_ended: bool,
) -> None:
    async with worker_db() as s:
        agent, check = await setup_agent_with_check(s)
        began = utc_now() - 3 * MINUTE
        s.add_all(outage(check, agent, began)[:4])
        user, token = await user_with_token(
            s, "viewer", ["*"], username=f"on-it-{uuid4().hex[:8]}"
        )
        _, session = await AuthCoreService().create_session(s, user.id)
        if not is_on_it:
            s.add(
                OutageAcknowledgement(
                    check_id=check.id,
                    failed_at=began,
                    acknowledged_at=began,
                    acknowledged_by="somebody",
                )
            )
        await s.commit()
        user_id, check_id = user.id, check.id

    async def end() -> None:
        async with worker_db() as s:
            await SessionCRUD.delete_active_for_user(s, user_id)
            await s.execute(
                update(ApiToken)
                .where(ApiToken.user_id == user_id)
                .values(revoked_at=func.now())
            )
            await s.commit()

    def then_ended(write: Callable[..., Awaitable[Any]]) -> Any:
        async def ended(*asked: Any) -> Any:
            written = await write(*asked)
            if is_ended:
                await end()
            return written

        return staticmethod(ended)

    for name in ("add", "delete_by_ids"):
        monkeypatch.setattr(
            OutageAcknowledgementCRUD,
            name,
            then_ended(getattr(OutageAcknowledgementCRUD, name)),
        )

    refused, said = await _send(
        surface,
        session if surface == "page" else token,
        check_id,
        began,
        is_on_it=is_on_it,
    )

    async with worker_db() as s:
        stored = await s.scalar(
            select(func.count())
            .select_from(OutageAcknowledgement)
            .where(OutageAcknowledgement.check_id == check_id)
        )
    assert (refused, stored) == (is_ended, int(is_on_it is not is_ended)), said
