"""v1's check routes speak of the types an agent runs, and of no other: its published
contract lists them, so a client may hold no more."""

import pytest
from app.models.enum_model import CheckType
from app.schemas.admin_check_schema import AdminCheckFilters
from app.schemas.check_schema import CheckCreate, CheckResponse, CheckUpdate
from app.schemas.check_type_schema import AGENT_CHECK_TYPES
from pydantic import ValidationError

MAKE = {"display_name": "n", "target": "h"}


def test_every_type_but_the_heartbeat_is_an_agents() -> None:
    assert set(CheckType) - set(AGENT_CHECK_TYPES) == {CheckType.HEARTBEAT}


@pytest.mark.parametrize("kind", AGENT_CHECK_TYPES)
def test_a_type_an_agent_runs_is_taken(kind: CheckType) -> None:
    assert CheckCreate.model_validate({**MAKE, "check_type": kind}).check_type is kind


def test_a_heartbeat_is_made_changed_and_listed_elsewhere() -> None:
    for read in (
        lambda: CheckCreate.model_validate({**MAKE, "check_type": "heartbeat"}),
        lambda: CheckUpdate.model_validate({"check_type": "heartbeat"}),
        lambda: AdminCheckFilters.model_validate({"check_type": "heartbeat"}),
    ):
        with pytest.raises(ValidationError, match="heartbeat has routes of its own"):
            read()


def test_the_answers_schema_holds_the_published_list() -> None:
    shown = CheckResponse.model_json_schema(mode="serialization")["properties"]
    assert shown["check_type"]["enum"] == [
        "ping",
        "http",
        "tcp",
        "json",
        "dns",
        "mysql",
        "postgres",
        "synthetic",
    ]
