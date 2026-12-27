"""What a check asserts of its answer, as an input sends it and a response shows it.

The rules are `app.shared.check_assertion`'s, which the agent judges by; the JSON schema
here documents them.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Self

from pydantic import AfterValidator, BeforeValidator, Field, WithJsonSchema
from pydantic_core import PydanticCustomError

from app.schemas.base_schema import storable_json
from app.shared.check_assertion import (
    MAX_ASSERTIONS,
    MAX_QUERY_CHARS,
    MAX_VALUE_CHARS,
    PAGE_OPERATORS,
    PAGE_SUBJECTS,
    QUERY_OPERATORS,
    VALUELESS,
    parse_assertions,
)

_PAGE_ENTRY = {
    "type": "object",
    "description": "What an http check asserts of the page",
    "properties": {
        "on": {
            "type": "string",
            "enum": list(PAGE_SUBJECTS),
            "description": "The page's title, or its whole body as sent",
        },
        "op": {
            "type": "string",
            "enum": list(PAGE_OPERATORS),
            "description": "`matches` finds a Python regular expression. Each is "
            "case-sensitive",
        },
        "value": {"type": "string", "minLength": 1, "maxLength": MAX_VALUE_CHARS},
    },
    "required": ["on", "op", "value"],
}
_QUERY_ENTRY = {
    "type": "object",
    "description": "What a json check asserts of what a query finds",
    "properties": {
        "query": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_QUERY_CHARS,
            "description": "A JSONata expression",
        },
        "op": {
            "type": "string",
            "enum": list(QUERY_OPERATORS),
            "description": "`matches` finds a Python regular expression; `age_lt` "
            "holds for a time (ISO 8601, or Unix seconds or milliseconds) less than "
            "`value` ago; `exists` and `not_empty` take no value",
        },
        "value": {
            "description": "Compared as the type the query finds. `between` takes two "
            "numbers, the lower first; `age_lt` a time such as `90s`, `10m`, `2h`, `1d`",
            "anyOf": [
                {"type": "string", "maxLength": MAX_VALUE_CHARS},
                {"type": "number"},
                {"type": "boolean"},
                {
                    "type": "array",
                    "items": {"anyOf": [{"type": "string"}, {"type": "number"}]},
                    "minItems": 2,
                    "maxItems": 2,
                },
            ],
        },
    },
    "required": ["query", "op"],
}
_DOCUMENTED = WithJsonSchema(
    {
        "type": "array",
        "minItems": 1,
        "maxItems": MAX_ASSERTIONS,
        "items": {"anyOf": [_PAGE_ENTRY, _QUERY_ENTRY]},
    }
)
_DESCRIPTION = Field(
    description="What the answer must hold, beside its status: every entry, or the "
    "check fails and names each that does not hold"
)

# The most assertions one request asks for, over all its checks, and the most their
# regular expressions hold together. Reading them holds up every other request: this
# many take a second or two.
MAX_ASSERTIONS_AT_ONCE = 50_000
MAX_PATTERN_CHARS_AT_ONCE = 500_000


def require_assertions_bounded(checks: Iterable[object]) -> None:
    """Refuse `checks`, each as its input sent it and in any shape, whose assertions
    take too long to read in one go. It reads none of them.

    Raises:
        ValueError: It says how many one request takes.
    """
    count = chars = 0
    for check in checks:
        assertions = check.get("assertions") if isinstance(check, Mapping) else None
        entries = assertions if isinstance(assertions, list) else ()
        count += len(entries)
        for entry in entries:
            if isinstance(entry, Mapping) and entry.get("op") == "matches":
                value = entry.get("value")
                chars += len(value) if isinstance(value, str) else 0
    if count > MAX_ASSERTIONS_AT_ONCE or chars > MAX_PATTERN_CHARS_AT_ONCE:
        raise ValueError(
            f"One request takes at most {MAX_ASSERTIONS_AT_ONCE:,} assertions, whose "
            f"regular expressions hold at most {MAX_PATTERN_CHARS_AT_ONCE:,} characters "
            "together; send the checks in several"
        )


def assertions_bounded(checks: object) -> object:
    """A request's list of checks as it was sent, before any check of it is read.

    Raises:
        PydanticCustomError: As `require_assertions_bounded`.
    """
    if isinstance(checks, list):
        try:
            require_assertions_bounded(checks)
        except ValueError as e:
            # A refusal names its rule and field, not the rule's words.
            raise PydanticCustomError(
                "too_many_assertions", "{why}", {"why": str(e)}
            ) from e
    return checks


def _one_break(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _without_breaks(entry: dict[str, Any]) -> str:
    """`entry` with each line break as a browser posts it, to compare it by."""
    return json.dumps(
        {
            field: _one_break(text) if isinstance(text, str) else text
            for field, text in entry.items()
        },
        sort_keys=True,
    )


def as_stored(
    sent: list[dict[str, Any]], stored: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """The assertions a form `sent`, each one nobody changed as it is `stored`: a
    browser posts every line break one way, whichever the check has."""
    kept = {_without_breaks(entry): entry for entry in stored or ()}
    return [kept.get(_without_breaks(entry), entry) for entry in sent]


def _parsed(value: object) -> object:
    """The list as it is stored; null is none."""
    return None if value is None else parse_assertions(value)


AssertionsField = Annotated[
    Annotated[list[dict[str, Any]], AfterValidator(storable_json), _DOCUMENTED] | None,
    BeforeValidator(_parsed),
    _DESCRIPTION,
]
# A stored check's, read as it is.
StoredAssertions = Annotated[
    Annotated[list[dict[str, Any]], _DOCUMENTED] | None, _DESCRIPTION
]


@dataclass(frozen=True)
class AssertionRow:
    """An assertion as the check form shows it: each part the text its field holds.
    Without any, the row to fill in."""

    on: str = ""
    query: str = ""
    op: str = ""
    value: str = ""
    # Whether the operator compares with a value; its field is hidden when not.
    valued: bool = True

    @classmethod
    def of(cls, entry: dict[str, Any]) -> Self:
        """The row of a stored entry, whatever it holds."""
        value = entry.get("value")
        values = value if isinstance(value, list) else [value]
        op = str(entry.get("op") or "")
        return cls(
            on=str(entry.get("on") or ""),
            query=str(entry.get("query") or ""),
            op=op,
            value=", ".join(str(each) for each in values if each is not None),
            valued=op not in VALUELESS,
        )
