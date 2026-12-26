"""Judges what a json check asserts of what its queries find
(`app.shared.check_assertion`). It runs where `_assertions` does.
"""

import json
import math
import re
import time
from datetime import UTC, datetime
from typing import Any

from app.checks._assertions import finds, shown
from app.shared.check_assertion import read_duration, read_number

# What a query finds when it finds nothing: a null is something found.
NOTHING = object()

# How far ahead of the agent's clock a time may be: one further on is in another zone
# than it says, or its clock is wrong, and would look fresh for as long.
_AHEAD_SECONDS = 300
# From here a number of seconds would be past the year 5000, so it is milliseconds;
# and from here one of milliseconds would, so it is neither.
_MILLISECONDS_FROM = 1e11
_NO_TIME_FROM = 1e14
_DATE = re.compile(r"\d{8}", re.A)
_MAX_NUMBER_BITS = 1024
_QUERY_CHARS = 100
_UNITS = (("d", 86400), ("h", 3600), ("min", 60), ("s", 1))

# What is said of a query whose assertion does not hold, before what was found.
_SAID = {
    "eq": "is not {}",
    "ne": "is {}",
    "exists": "is not there",
    "not_empty": "is empty",
    "gt": "is not over {}",
    "lt": "is not under {}",
    "between": "is not between {} and {}",
    "contains": "does not contain {}",
    "matches": "does not match {}",
    "age_lt": "is not under {} old",
}


def _number(found: object) -> int | float | None:
    """`found` as a number, when it is one or a text that reads as one."""
    if isinstance(found, bool):
        return None
    if isinstance(found, int | float):
        # Python reads a NaN and an infinity in an answer, though JSON has none.
        return found if isinstance(found, int) or math.isfinite(found) else None
    return read_number(found) if isinstance(found, str) else None


def _equals(found: object, value: str) -> bool:
    """Whether `found` is what the text `value` says, by the type found."""
    if isinstance(found, str):
        return found == value
    if found is None or isinstance(found, bool):
        return json.dumps(found) == value.strip().lower()
    if isinstance(found, int | float):
        return read_number(value) == found
    return False


def _contains(found: object, value: str) -> bool:
    if isinstance(found, str):
        return value in found
    return isinstance(found, list) and any(_equals(each, value) for each in found)


def _searched(found: object) -> str | None:
    """The text a pattern is searched for in: a text, or a number as it is written."""
    if isinstance(found, str):
        return found
    if isinstance(found, bool) or _number(found) is None or _is_huge(found):
        return None
    return json.dumps(found)


def _is_huge(found: object) -> bool:
    """Whether it is a number Python takes long to write, or refuses to."""
    return isinstance(found, int) and found.bit_length() > _MAX_NUMBER_BITS


def _matches(number: int, found: object, value: str) -> bool:
    text = _searched(found)
    return text is not None and finds(number, value, text)


def _between(found: object, low: str, high: str) -> bool:
    number, least, most = _number(found), read_number(low), read_number(high)
    if number is None or least is None or most is None:
        return False
    return least <= number <= most


def _over(found: object, value: str) -> bool:
    number, limit = _number(found), read_number(value)
    return number is not None and limit is not None and number > limit


def _under(found: object, value: str) -> bool:
    number, limit = _number(found), read_number(value)
    return number is not None and limit is not None and number < limit


def _moment(found: object) -> float | None:
    """`found` as Unix seconds: a time in ISO 8601 (UTC when it names no zone), or a
    number of seconds or milliseconds. None for anything else."""
    number = _number(found)
    if number is not None and not (isinstance(found, str) and _DATE.fullmatch(found)):
        if abs(number) >= _NO_TIME_FROM:
            return None
        return number / 1000 if abs(number) >= _MILLISECONDS_FROM else float(number)
    if not isinstance(found, str):
        return None
    try:
        read = datetime.fromisoformat(found.strip())
        return (read if read.tzinfo else read.replace(tzinfo=UTC)).timestamp()
    except ValueError, OverflowError:
        return None


def _span(seconds: float) -> str:
    """`seconds` in its two largest units: `3 h 12 min`."""
    left = int(seconds)
    parts = []
    for name, size in _UNITS:
        if left >= size:
            parts.append(f"{left // size} {name}")
            left %= size
        elif parts:
            break
    return " ".join(parts[:2]) or "0 s"


def _age_failure(found: object, limit: str) -> str | None:
    """Why the time `found` is not under `limit` old; None when it is."""
    moment = _moment(found)
    if moment is None:
        return ", which is no time it can read"
    age = time.time() - moment
    if age < -_AHEAD_SECONDS:
        return f", which is {_span(-age)} ahead of the agent's clock"
    return None if age < read_duration(limit) else f", {_span(age)} old"


def _described(found: object) -> str:
    """`found` as a failure quotes it: never a whole list or object."""
    if found is NOTHING:
        return "nothing"
    if isinstance(found, str):
        return shown(found)
    if _is_huge(found):
        return "a number of over 300 digits"
    if found is None or isinstance(found, bool | int | float):
        return json.dumps(found)
    if isinstance(found, list):
        return f"a list of {len(found)}"
    return f"an object of {len(found)}" if isinstance(found, dict) else "no value"


def _holds(number: int, found: object, op: str, value: Any) -> bool:
    match op:
        case "eq":
            return _equals(found, value)
        case "ne":
            # Neither equal nor different: a path that finds several values would
            # differ from each of them.
            return not isinstance(found, list | dict) and not _equals(found, value)
        case "exists":
            return True
        case "not_empty":
            return found is not None and found not in ("", [], {})
        case "gt":
            return _over(found, value)
        case "lt":
            return _under(found, value)
        case "between":
            return _between(found, *value)
        case "contains":
            return _contains(found, value)
        case _:
            return _matches(number, found, value)


def named(query: str) -> str:
    """A query as a failure names it: on one line, and never much of it."""
    line = " ".join(query.split())
    return line if len(line) <= _QUERY_CHARS else f"{line[:_QUERY_CHARS]}..."


def value_failure(number: int, entry: dict[str, Any], found: object) -> str | None:
    """What of `found`, which the query of the `number`th entry found, is not as the
    entry says; None when it is. Nothing found holds nothing: not even `ne`.

    Raises:
        UnreadablePatternError: The pattern cannot be read.
    """
    op, value = entry["op"], entry.get("value")
    more: str | None = ""
    if found is not NOTHING:
        if op == "age_lt":
            more = _age_failure(found, entry["value"])
        elif _holds(number, found, op, value):
            more = None
    if more is None:
        return None
    values = value if isinstance(value, list) else [value]
    if op == "ne" and (found is NOTHING or isinstance(found, list | dict)):
        return (
            f"{named(entry['query'])} cannot be compared with {_quoted(value)}: "
            f"found {_described(found)}"
        )
    quoted = values if op in ("gt", "lt", "between", "age_lt") else map(_quoted, values)
    return (
        f"{named(entry['query'])} {_SAID[op].format(*quoted)}: "
        f"found {_described(found)}{more}"
    )


def _quoted(value: str | None) -> str:
    return "" if value is None else shown(value)
