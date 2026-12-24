"""
Base Pydantic schemas with common configurations.
"""

import math
import unicodedata
from datetime import datetime
from ipaddress import ip_address
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)

from app.core.datetime_utils import utc_now
from app.core.encrypted_types import encrypted_length
from app.core.storable_text import storable_text

# Control (C0, DEL, C1), format (bidi overrides, zero-width), and line and
# paragraph separators: each one breaks a line or changes how text around it reads.
# A lone surrogate (a JSON "\ud800") is text UTF-8 cannot encode: no page, column
# or log line can hold it.
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

MAX_TAGS = 100
MAX_TAG_LENGTH = 100
# How many objects and arrays a JSON value an input sets may nest: one nested
# past it is refused (422), so no later walk of it (a mask, an encoder, a
# selector match) can recurse past Python's limit and answer 500.
MAX_JSON_DEPTH = 64


def upper_or_none(value: object) -> object:
    """Normalize an uppercase-valued enum input: ``""`` is unset, any other
    string is uppercased (``get`` -> ``GET``) before the enum validates it."""
    if isinstance(value, str):
        return value.strip().upper() or None
    return value


def refuse_control_chars(value: str) -> str:
    """Refuse a string holding a control character (a newline, NUL, ESC, NEL,
    a line separator, a bidi override...).

    Stripping trims only the ends, so without this a value such as
    ``"web01\\nedge"`` is stored and shown on every page that names it.
    """
    if any(unicodedata.category(c) in _REFUSED_CATEGORIES for c in value):
        raise ValueError("must not contain control characters")
    return value


# What a search filter refuses: a control character (C0, DEL, C1; NUL among
# them), a lone surrogate, a line or paragraph separator, and the bidi
# embedding, override and isolate characters. The other format characters (a
# zero-width joiner in an emoji sequence, a ZWNJ in Persian, a soft hyphen) are
# in names people store, so a search for such a name must be allowed.
_SEARCH_REFUSED_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})
_BIDI_CONTROLS = frozenset("‪‫‬‭‮⁦⁧⁨⁩")


def refuse_search_controls(value: str) -> str:
    """Refuse a search or filter string holding a character no name it matches
    can usefully hold: a control character, a lone surrogate, a line or
    paragraph separator, a bidi embedding, override or isolate."""
    if any(
        c in _BIDI_CONTROLS or unicodedata.category(c) in _SEARCH_REFUSED_CATEGORIES
        for c in value
    ):
        raise ValueError("must not contain control characters")
    return value


# What a note that spans lines may hold of the control characters.
_NOTE_WHITESPACE = frozenset("\n\r\t")


def refuse_control_chars_in_notes(value: str) -> str:
    """Refuse a control character other than a line break or tab (a NUL, ESC,
    a bidi override...) in text that may span lines."""
    if any(
        c not in _NOTE_WHITESPACE and unicodedata.category(c) in _REFUSED_CATEGORIES
        for c in value
    ):
        raise ValueError("must not contain control characters")
    return value


def blank_to_none(value: object) -> object:
    """An empty or all-space string is unset."""
    if isinstance(value, str) and not value.strip():
        return None
    return value


def canonical_ip(value: str | None) -> str | None:
    """An IPv4 or IPv6 address in its canonical text form; anything else is refused."""
    if value is None:
        return None
    # An IPv6 zone id may be any text, a control character included.
    refuse_control_chars(value)
    try:
        return str(ip_address(value))
    except ValueError:
        # The refused text is not repeated: the message reaches the UI's toast.
        raise ValueError("not a valid IP address") from None


def _refuse_unstorable(value: object) -> None:
    """Refuse a string no column can store, at any depth of `value`, and a
    value nesting objects and arrays deeper than MAX_JSON_DEPTH. Walked with
    a stack, never recursion, so no input can exhaust Python's limit here."""
    pending: list[tuple[object, int]] = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, str):
            if not storable_text(item):
                # The refused text is not repeated: no response or log line can hold it.
                raise ValueError("must hold only text UTF-8 can encode, with no NUL")
        elif isinstance(item, dict | list):
            if depth >= MAX_JSON_DEPTH:
                raise ValueError(
                    f"nests deeper than {MAX_JSON_DEPTH} levels of objects and arrays"
                )
            children = (
                [part for pair in item.items() for part in pair]
                if isinstance(item, dict)
                else item
            )
            pending.extend((child, depth + 1) for child in children)


def refuse_unstorable_text(value: str) -> str:
    """Refuse text no column can store (`app.core.storable_text`): a NUL or a
    lone surrogate."""
    _refuse_unstorable(value)
    return value


def storable_json[T](value: T) -> T:
    """Refuse a JSON value holding, at any depth, a key or string no column can
    store (`app.core.storable_text`)."""
    _refuse_unstorable(value)
    return value


def finite_json[T](value: T) -> T:
    """Refuse a JSON value holding, at any depth, a NaN or an infinity: Python
    reads them, but they are not JSON, and a JSONB column refuses them. Run after
    `storable_json`, which bounds the depth."""
    pending: list[object] = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("must hold only finite numbers")
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return value


StorableText = Annotated[str, AfterValidator(refuse_unstorable_text)]
"""Text an input sets that may hold any character a column can store: a
password, a script, a URL. Text a person reads is PlainText or NoteText."""

# The characters the encrypted target column holds (`EncryptedString(1000)` on
# `checks.target`): the Fernet token, not the plaintext. A connection string is
# not held to it: it is stored in `check_config`, an unbounded encrypted Text.
ENCRYPTED_COLUMN_CHARS = 1000


def fits_encrypted_column(value: str) -> str:
    """Refuse a value whose encrypted form the column cannot hold (a character
    limit lets a non-ASCII value through: 400 Cyrillic letters are 800 bytes)."""
    if encrypted_length(value) > ENCRYPTED_COLUMN_CHARS:
        raise ValueError(
            "is too long to store encrypted: at most 687 bytes as UTF-8 "
            "(687 ASCII characters, fewer of other scripts)"
        )
    return value


EncryptedText = Annotated[
    str,
    AfterValidator(refuse_unstorable_text),
    AfterValidator(fits_encrypted_column),
]
"""StorableText that is stored encrypted: its token must fit the column."""

PlainText = Annotated[str, AfterValidator(refuse_control_chars)]
"""Free text an input sets on one line: a name, a hostname, a version."""

DisplayName = Annotated[str, AfterValidator(refuse_search_controls)]
"""The name of a check, alert or notification provider as an input sets it:
refused exactly as a search filter is (`refuse_search_controls`), so every name
stored is found by its own text, and no bidi control in it reorders what lists
and notifications show around it. A zero-width joiner, a ZWNJ or a soft hyphen
is kept, as a search for it is. A stored row is read as it is: only a name an
input sends is held to this."""

NoteText = Annotated[str, AfterValidator(refuse_control_chars_in_notes)]
"""Free text that may span lines: a description, a reason."""

StorableJson = Annotated[
    dict[str, Any], AfterValidator(storable_json), AfterValidator(finite_json)
]
"""A free-form JSON object an input sets: settings, parameters, a job's result."""

StorableMetrics = Annotated[dict[str, Any], AfterValidator(storable_json)]
"""A result's metrics: stored as text, so a NaN or an infinity in them is kept.
Refused, it would cost the whole result, and with it what the check found."""

# The largest value of a PostgreSQL integer column.
INT4_MAX = 2**31 - 1


def fits_count_column(value: int) -> int:
    """A count at the nearest value its column holds: never refused, since a
    refused heartbeat costs the agent's liveness."""
    return min(max(value, 0), INT4_MAX)


ReportedCount = Annotated[int, AfterValidator(fits_count_column)]
"""A count or size an agent reports about itself, from 0 to its column's edge."""

# The last second of the year 9999, the latest time a datetime holds: past any
# load, percentage or Unix time an agent can measure.
_MAX_FIGURE = 253_402_300_799


def possible_figure(value: float | None) -> float | None:
    """`value`, or None when it is not a figure an agent can measure: not finite,
    negative, or past any time."""
    if value is None or not 0 <= value <= _MAX_FIGURE:
        return None
    return value


ReportedFigure = Annotated[float | None, AfterValidator(possible_figure)]
"""A load, percentage or Unix time an agent reports, or None: read so on a
stored row too, whose figure no page or JSON answer could show."""

IpAddressText = Annotated[
    str | None, BeforeValidator(blank_to_none), AfterValidator(canonical_ip)
]
"""An optional IP address: blank is unset, anything else must parse."""

Tag = Annotated[
    str, Field(max_length=MAX_TAG_LENGTH), AfterValidator(refuse_control_chars)
]
TagList = Annotated[list[Tag], Field(max_length=MAX_TAGS)]
"""An input's tags: at most MAX_TAGS, each one line of at most MAX_TAG_LENGTH."""


def refuse_comma(value: str) -> str:
    """Refuse a tag of an agent or a check holding a comma: web forms and filters
    send tags as one comma-joined field, so such a tag would come back split in two
    (and an agent's tags decide which checks, synthetic ones included, it runs)."""
    if "," in value:
        raise ValueError("a tag must not contain a comma")
    return value


AgentTag = Annotated[Tag, AfterValidator(refuse_comma)]
AgentTagList = Annotated[list[AgentTag], Field(max_length=MAX_TAGS)]
"""An agent's tags as input: a TagList whose tags hold no comma."""

CheckTagList = AgentTagList
"""A check's tags as input, held as an agent's are."""

_AGENT_TAG_LIST = TypeAdapter(AgentTagList)


def storable_tags(tags: list[str]) -> list[str] | None:
    """`tags` as an agent's AgentTagList stores them, or None when they do not
    fit one."""
    try:
        return _AGENT_TAG_LIST.validate_python(tags)
    except ValidationError:
        return None


def at_most(limit: int) -> AfterValidator:
    """Refuses a number past `limit`. For a field v1 of the API published with
    no maximum: `Field(le=...)` would publish one, which the v1 contract refuses,
    so the field's description says it."""

    def check(value: int) -> int:
        if value > limit:
            raise ValueError(f"must be at most {limit}")
        return value

    return AfterValidator(check)


# A count or a number of minutes, from 1 to the most an integer column holds.
StorableCount = Annotated[int, Field(ge=1), at_most(2**31 - 1)]


class BaseSchema(BaseModel):
    """Base schema with common configuration."""

    model_config = ConfigDict(
        from_attributes=True,  # Allow creation from ORM models
        populate_by_name=True,  # Allow population by field name or alias
        str_strip_whitespace=True,  # Strip whitespace from strings
        json_schema_extra={"example": {}},  # Subclasses should override
    )


class TimestampSchema(BaseSchema):
    """Schema with timestamp fields."""

    created_at: datetime = Field(..., description="When the record was created")
    updated_at: datetime = Field(..., description="When the record was last updated")


class ResponseSchema(BaseSchema):
    """Base schema for API responses."""

    success: bool = Field(..., description="Whether the request was successful")
    message: str | None = Field(None, description="Optional message")
    data: Any = Field(None, description="Response data")


class AgentErrorResponse(BaseSchema):
    """The error body the agent-protocol routes document (their 401/404 answers)."""

    error: str = Field(..., description="Error type or code")
    message: str = Field(..., description="Human-readable error message")
    details: dict[str, Any] | None = Field(None, description="Additional error details")
    timestamp: datetime = Field(
        default_factory=utc_now, description="When the error occurred (UTC)"
    )
