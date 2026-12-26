"""What a check asserts of the answer it gets: the one form of the check field
`assertions`.

Both sides read it here, so what the server accepts the agent can judge. Each entry is
a subject, an operator and a value, and every entry must hold:

- an http check asserts about the page: `{"on": "body", "op": "contains",
  "value": "Welcome"}`.

A value is kept as text, whatever it was sent as.
"""

import re
import warnings
from collections.abc import Callable
from typing import Any

MAX_ASSERTIONS = 20
MAX_VALUE_CHARS = 500

# What an http check's entry is about, and what it can ask of it.
PAGE_SUBJECTS = ("title", "body")
PAGE_OPERATORS = ("contains", "not_contains", "matches")


def _text(value: object) -> str:
    """`value` as the text it is kept as.

    Raises:
        ValueError: It is no text, or too long, or blank.
    """
    if not isinstance(value, str):
        raise ValueError("needs a value, as text")
    if not value.strip():
        raise ValueError("needs a value")
    if len(value) > MAX_VALUE_CHARS:
        raise ValueError(f"takes a value of at most {MAX_VALUE_CHARS} characters")
    return value


def _pattern(value: object) -> str:
    text = _text(value)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            re.compile(text)
    except (re.error, OverflowError, RecursionError) as e:
        raise ValueError("needs a regular expression Python can read") from e
    return text


# How each operator reads its value.
_VALUES: dict[str, Callable[[object], str]] = {
    "contains": _text,
    "not_contains": _text,
    "matches": _pattern,
}


def _page_entry(entry: dict[str, Any]) -> dict[str, Any]:
    if entry.keys() - {"on", "op", "value"}:
        raise ValueError("takes `on`, `op` and `value` alone")
    if entry["on"] not in PAGE_SUBJECTS:
        raise ValueError(f"needs an `on`, one of {', '.join(PAGE_SUBJECTS)}")
    op = entry.get("op")
    if op not in PAGE_OPERATORS:
        raise ValueError(f"needs an `op`, one of {', '.join(PAGE_OPERATORS)}")
    return {"on": entry["on"], "op": op, "value": _VALUES[op](entry.get("value"))}


def _entry(entry: object) -> dict[str, Any]:
    if isinstance(entry, dict) and "on" in entry:
        return _page_entry(entry)
    raise ValueError("needs an `on`, an `op` and a `value`")


def parse_assertions(value: object) -> list[dict[str, Any]]:
    """`value` as a check stores it: a list of entries, in the order given.

    Raises:
        ValueError: No list, an empty or too long one, or an entry nothing can judge.
            The message names the entry by its number and quotes nothing of it.
    """
    if not isinstance(value, list) or not value:
        raise ValueError("Assertions must be a list of at least one")
    if len(value) > MAX_ASSERTIONS:
        raise ValueError(f"A check takes at most {MAX_ASSERTIONS} assertions")
    parsed = []
    for number, entry in enumerate(value, start=1):
        try:
            parsed.append(_entry(entry))
        except ValueError as e:
            raise ValueError(f"Assertion {number} {e}") from e
    return parsed


def require_assertions_of(
    check_type: str, assertions: list[dict[str, Any]] | None, method: str | None = None
) -> None:
    """Refuse assertions a check of `check_type` that asks by `method` cannot judge.

    Raises:
        ValueError: It says what the type takes.
    """
    if not assertions:
        return
    if check_type != "http":
        raise ValueError("Only an http check takes assertions")
    if method == "HEAD":
        raise ValueError("The answer to HEAD has no body to assert anything of")
    if any("on" not in entry for entry in assertions):
        raise ValueError("An http check's assertions each say what they are `on`")
