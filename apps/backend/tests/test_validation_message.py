"""What a person reads when a schema refuses what they typed."""

import pytest
from app.core.exceptions import validation_message
from pydantic import BaseModel, Field, ValidationError


class _Typed(BaseModel):
    target: str = Field(min_length=1, max_length=5)
    code: str = Field(default="abc", min_length=3)


def _refusal(**typed: str) -> str:
    with pytest.raises(ValidationError) as refused:
        _Typed(**typed)
    return validation_message(refused.value)


def test_a_field_left_empty_is_said_to_be_empty() -> None:
    assert _refusal(target="") == "target: it is empty, fill it in"


def test_a_field_too_short_is_told_how_long_it_must_be() -> None:
    assert _refusal(target="x", code="") == (
        "code: String should have at least 3 characters"
    )
