"""A failed result has two fields for what went wrong, and they can seem to disagree
(`content_mismatch` beside `unknown_error`). Whoever reads one is told which to go by:
every tool that gives a result, and the API's own document."""

from __future__ import annotations

import pytest
from app.core.admin_openapi import admin_openapi_schema
from app.main import app
from app.mcp.tools import check_runs, checks

pytestmark = pytest.mark.unit

GIVE_A_RESULT = [
    "get_check_results",
    "get_check_result",
    "test_check",
    "run_check_now",
    "get_check_run",
]


@pytest.mark.parametrize("name", GIVE_A_RESULT)
def test_a_tool_that_gives_a_result_says_which_to_read(name: str) -> None:
    (tool,) = [t for t in [*checks.TOOLS, *check_runs.TOOLS] if t.name == name]
    said = tool.description or ""
    assert "read error_kind" in said, said
    assert "error_type" in said, said


@pytest.mark.parametrize("schema", ["AdminCheckResult", "CheckRunResult"])
def test_the_api_document_says_which_to_read(schema: str) -> None:
    fields = admin_openapi_schema(app)["components"]["schemas"][schema]["properties"]
    assert "the one to read" in fields["error_kind"]["description"]
    assert "Read `error_kind`" in fields["error_type"].get("description", "")
