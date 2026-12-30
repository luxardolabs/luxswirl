"""Heartbeat groups for tests: made, called by their key, and read back."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.main import app
from app.models.enum_model import UserRole
from app.schemas.heartbeat_group_schema import (
    HeartbeatGroupCreate,
    HeartbeatGroupResponse,
)
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.heartbeats import DAY

EDITOR = UserRole.EDITOR


async def make_group(
    db: AsyncSession, name: str = "backups", **over: Any
) -> tuple[UUID, str]:
    """A group's id, and the path its jobs call without their name."""
    group = await HeartbeatGroupCoreService.create_group(
        db,
        EDITOR,
        HeartbeatGroupCreate(
            **{"name": name, "defaults": {"period_seconds": DAY}, **over}
        ),
    )
    assert group.ping_path is not None
    return group.id, group.ping_path


async def read_group(db: AsyncSession, group_id: UUID) -> HeartbeatGroupResponse:
    return await HeartbeatGroupCoreService.get_group(db, EDITOR, group_id)


def the_jobs_machine() -> AsyncClient:
    """A client with no session and no token but the address itself."""
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
