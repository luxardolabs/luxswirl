"""What a JSON check's value equals: a boolean its own name alone, a number the same
number, and a null, an array or an object nothing."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.checks._answer_query import JsonQuestion, quick_verdict

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "expected", "equal"),
    [
        (True, "true", True),
        (True, "True", True),
        (False, "false", True),
        (False, "true", False),
        (True, "false", False),
        (False, "ok", False),
        (False, "healthy", False),
        (False, "", False),
        (False, "0", False),
        (False, "1", False),
        (True, "1", False),
        (True, "ok", False),
        (1, "1", True),
        (1, "true", False),
        (0, "0", True),
        (0, "false", False),
        (200, "200", True),
        (200, "201", False),
        (0.5, "0.5", True),
        (3.0, "3", True),
        ("false", "false", True),
        ("ok", "OK", False),
        (None, "null", False),
        (None, "None", False),
        (["a", "b"], '["a","b"]', False),
        ({"a": 1}, '{"a":1}', False),
    ],
)
def test_what_a_value_equals(value: Any, expected: str, equal: bool) -> None:
    verdict = quick_verdict(
        json.dumps({"v": value}).encode(), JsonQuestion("v", expected, "equals", 5.0)
    )

    assert verdict is not None
    assert verdict.success is equal, verdict.error
