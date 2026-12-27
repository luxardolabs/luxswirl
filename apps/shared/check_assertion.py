"""What a check asserts of the answer it gets: the one form of the check field
`assertions`.

Both sides read it here, so what the server accepts the agent can judge. Each entry is
a subject, an operator and a value, and every entry must hold:

- an http check asserts about the page: `{"on": "body", "op": "contains",
  "value": "Welcome"}`;
- a json check about what a JSONata query finds: `{"query": "queue.depth", "op": "lt",
  "value": "100"}`.

A value is kept as text, whatever it was sent as, and compared as the type of what the
query found, so a web form, an import and the API all say one thing one way.
"""

import json
import math
import re
import warnings
from collections.abc import Callable
from functools import lru_cache
from importlib import import_module
from typing import Any

MAX_ASSERTIONS = 20
MAX_VALUE_CHARS = 500
MAX_QUERY_CHARS = 500

# What an http check's entry is about, and what it can ask of it.
PAGE_SUBJECTS = ("title", "body")
PAGE_OPERATORS = ("contains", "not_contains", "matches")
# What a json check's entry can ask of what its query finds; the last asks how long ago
# the time found was.
QUERY_OPERATORS = (
    *("eq", "ne", "exists", "not_empty", "gt", "lt", "between"),
    *("contains", "matches", "age_lt"),
)
# The operators that compare with nothing.
VALUELESS = frozenset({"exists", "not_empty"})

# The half of `re.compile` that takes no longer than the pattern is long.
_REGEX_READER = import_module("re._parser")

_NUMBER = re.compile(r"\s*([+-]?[0-9]+)(\.[0-9]+)?([eE][+-]?[0-9]+)?\s*")
_MAX_NUMBER_CHARS = 100
_DURATION = re.compile(r"\s*([0-9]{1,9}(?:\.[0-9]{1,3})?)\s*([smhd])\s*")
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def read_number(text: str) -> int | float | None:
    """The number `text` is, or None when it is none."""
    if len(text) > _MAX_NUMBER_CHARS or not (found := _NUMBER.fullmatch(text)):
        return None
    if found[2] is None and found[3] is None:
        return int(found[1])
    number = float(text)
    return number if math.isfinite(number) else None


def read_duration(text: str) -> float:
    """The seconds of `90s`, `10m`, `1.5h` or `2d`.

    Raises:
        ValueError: It is none, or no time at all.
    """
    found = _DURATION.fullmatch(text)
    if found is None or not (seconds := float(found[1]) * _SECONDS[found[2]]):
        raise ValueError("needs a value such as 90s, 10m, 2h or 1d")
    return seconds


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


def _scalar(value: object) -> str:
    """A number, true or false may be sent as itself."""
    if isinstance(value, bool | int | float):
        # Written whole, an integer of thousands of digits is refused (ValueError).
        return _text(json.dumps(value))
    return _text(value)


def _number(value: object) -> str:
    text = _scalar(value).strip()
    if read_number(text) is None:
        raise ValueError("needs a number as its value")
    return text


def _range(value: object) -> list[str]:
    ends = value.split(",") if isinstance(value, str) else value
    if not isinstance(ends, list) or len(ends) != 2:
        raise ValueError("needs two numbers as its value, the lower one first")
    low, high = _number(ends[0]), _number(ends[1])
    if (read_number(low) or 0) > (read_number(high) or 0):
        raise ValueError("needs the lower number first")
    return [low, high]


def _duration(value: object) -> str:
    text = "".join(_text(value).split())
    read_duration(text)
    return text


# As many as one request may ask for (`check_assertion_schema`): it reads each several
# times, and an agent reads its checks' at every run.
@lru_cache(maxsize=20_000)
def _require_readable(pattern: str) -> None:
    """Refuse a regular expression Python cannot read.

    Raises:
        ValueError: It cannot be read.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            _REGEX_READER.parse(pattern)
    except (re.error, OverflowError, RecursionError) as e:
        raise ValueError("needs a regular expression Python can read") from e


def _pattern(value: object) -> str:
    """A regular expression, read but not compiled: compiled, one of 500 characters can
    take half a second (wide ranges of characters), on the event loop of whoever reads
    the check. What only compiling finds (a look-behind of no fixed width) fails the
    check's run by name."""
    text = _text(value)
    _require_readable(text)
    return text


# How each operator reads its value.
_VALUES: dict[str, Callable[[object], str | list[str]]] = {
    "contains": _scalar,
    "not_contains": _scalar,
    "matches": _pattern,
    "eq": _scalar,
    "ne": _scalar,
    "gt": _number,
    "lt": _number,
    "between": _range,
    "age_lt": _duration,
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


def _query_entry(entry: dict[str, Any]) -> dict[str, Any]:
    if entry.keys() - {"query", "op", "value"}:
        raise ValueError("takes `query`, `op` and `value` alone")
    query, op = entry["query"], entry.get("op")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("needs a `query`")
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"takes a query of at most {MAX_QUERY_CHARS} characters")
    if op not in QUERY_OPERATORS:
        raise ValueError(f"needs an `op`, one of {', '.join(QUERY_OPERATORS)}")
    if op in VALUELESS:
        if entry.get("value") not in (None, ""):
            raise ValueError(f"takes no value: `{op}` compares with none")
        return {"query": query, "op": op}
    return {"query": query, "op": op, "value": _VALUES[op](entry.get("value"))}


def _entry(entry: object) -> dict[str, Any]:
    if isinstance(entry, dict) and "on" in entry:
        return _page_entry(entry)
    if isinstance(entry, dict) and "query" in entry:
        return _query_entry(entry)
    raise ValueError("needs an `on` (http) or a `query` (json), an `op` and a `value`")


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
    subject = {"http": "on", "json": "query"}.get(check_type)
    if subject is None:
        raise ValueError("Only an http or json check takes assertions")
    if method == "HEAD":
        raise ValueError("The answer to HEAD has no body to assert anything of")
    # What is stored is judged too, and may be anything.
    if not isinstance(assertions, list) or any(
        not isinstance(entry, dict) or subject not in entry for entry in assertions
    ):
        raise ValueError(f"Each assertion of a {check_type} check has a `{subject}`")
