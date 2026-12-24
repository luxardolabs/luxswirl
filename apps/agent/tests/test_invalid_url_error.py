"""A target that does not parse fails its check, and the error quotes none of it: what
stands where the port would be can be the start of a password."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.shared.check_error import CheckFailureKind

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("check", [HTTPCheck, JSONCheck])
@pytest.mark.parametrize(
    "target",
    [
        "https://api.test:99999/",
        "https://bob:hunter2/x@api.test/",
        "https://bob:hunter2#x@api.test/",
        "https://bob:hunter2?x@api.test/",
        # A character the parser refuses in a host, naming the whole of it.
        "https://bob:hunter2@api.test\u2100/",
    ],
)
async def test_an_invalid_urls_error_quotes_none_of_it(
    check: type[HTTPCheck | JSONCheck], target: str
) -> None:
    result = await check(
        {
            "check_id": str(uuid4()),
            "name": "c",
            "check_type": "http",
            "target": target,
            "json_path": "a",
            "expected_value": "b",
        }
    ).run()

    assert result["success"] is False
    assert result["error_kind"] == CheckFailureKind.INVALID_CONFIG
    assert result["error"].startswith("Invalid URL")
    assert "hunter2" not in result["error"] and "bob" not in result["error"]
