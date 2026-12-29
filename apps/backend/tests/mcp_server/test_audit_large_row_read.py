"""Opening a call written before rows had a budget masks no more than a row holds now.

A row of a MiB took seconds to mask, on a thread name lookups share and with the row's
transaction open, so a few open panels held both up.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.core.audit_row_budget import ROW_LENGTH
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core import mcp_audit_core_service as audit
from app.services.core.mcp_audit_core_service import MCPAuditCoreService
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def test_a_large_row_is_cut_before_it_is_masked(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = MCPToolCall(
        tool_name="import_checks",
        arguments={"mode": "skip", "checks": [{"name": "word " * 600}] * 300},
        success=True,
        duration_ms=1,
    )
    db.add(row)
    await db.flush()
    masked: list[int] = []
    real = audit.masked_arguments

    def measured(arguments: dict[str, Any], *, digest: bool) -> dict[str, Any]:
        masked.append(len(json.dumps(arguments)))
        return real(arguments, digest=digest)

    monkeypatch.setattr(audit, "masked_arguments", measured)
    shown = await MCPAuditCoreService.get_call(db, row.id)

    assert shown is not None and shown.arguments["mode"] == "skip"
    assert "<not kept: " in json.dumps(shown.arguments)
    # A digest of what was cut before it was masked could prove a guess at a secret.
    assert "sha256" not in json.dumps(shown.arguments)
    assert len(masked) == 1 and masked[0] <= ROW_LENGTH
