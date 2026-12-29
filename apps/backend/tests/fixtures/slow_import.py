"""An import that takes long over some of its entries, under everything it holds."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.services.core.check_transfer_core_service import CheckTransferCoreService


def slow_entries(monkeypatch: pytest.MonkeyPatch, seconds: float, host: str) -> None:
    """Each entry whose target names `host` takes an import `seconds` longer to make."""
    real = CheckTransferCoreService._import_one

    async def slow(db: Any, agent_id: Any, check: Any, *args: Any, **kwargs: Any) -> str:
        if host in check.target:
            await asyncio.sleep(seconds)
        return await real(db, agent_id, check, *args, **kwargs)

    monkeypatch.setattr(CheckTransferCoreService, "_import_one", slow)
