"""An MCP call's audit row says which host a check points at, never the rest of the
URL: a path can be a token no credential pattern knows."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.services.core.mcp_audit_core_service import masked_arguments

SECRET = "path-token-words"
URL = f"https://api.example.test/v1/{SECRET}/status"
ORIGIN = "https://api.example.test"


@pytest.mark.parametrize(
    "arguments",
    [
        {"target": URL},
        {"nameserver": URL},
        {"changes": {"target": URL, "nameserver": URL}},
        {"items": [{"url": URL}]},
        {"checks": [{"name": "c", "target": URL}]},
        {"params": {"target": URL}},
        {"search": URL},
        {"description": f"see {URL}"},
        {"note": json.dumps({"description": f"see {URL}"})},
    ],
    ids=lambda a: json.dumps(a).replace(SECRET, "S")[:60],
)
def test_a_urls_path_is_not_kept(arguments: dict[str, Any]) -> None:
    kept = json.dumps(masked_arguments(arguments))
    assert SECRET not in kept
    assert "api.example.test" in kept


def test_what_a_check_points_at_is_kept() -> None:
    kept = masked_arguments(
        {
            "target": URL,
            "nameserver": "10.0.0.53",
            "items": [{"url": "tcp://db.example.test:5432"}, {"url": "a.test:80/x"}],
            "description": "the edge router",
        }
    )
    assert kept == {
        "target": ORIGIN,
        "nameserver": "10.0.0.53",
        "items": [{"url": "tcp://db.example.test:5432"}, {"url": "a.test:80"}],
        "description": "the edge router",
    }


def test_a_row_read_again_is_masked_the_same() -> None:
    once = masked_arguments({"target": URL, "description": f"see {URL} now"})
    assert masked_arguments(once) == once
