"""What a check asserts of its answer, as an input sends it and a response shows it.

The rules are `app.shared.check_assertion`'s, which the agent judges by; the JSON schema
here documents them.
"""

from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator, Field, WithJsonSchema

from app.schemas.base_schema import storable_json
from app.shared.check_assertion import (
    MAX_ASSERTIONS,
    MAX_VALUE_CHARS,
    PAGE_OPERATORS,
    PAGE_SUBJECTS,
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
_DOCUMENTED = WithJsonSchema(
    {"type": "array", "maxItems": MAX_ASSERTIONS, "items": _PAGE_ENTRY}
)
_DESCRIPTION = Field(
    description="What the answer must hold, beside its status: every entry, or the "
    "check fails and names each that does not hold"
)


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
