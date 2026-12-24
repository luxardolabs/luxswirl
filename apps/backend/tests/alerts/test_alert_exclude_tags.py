"""A global alert can leave out the checks that hold a tag."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.schemas.alert_trigger_config_schema import CheckFilters
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService


@pytest.mark.parametrize(
    ("filters", "tags", "covered"),
    [
        ({"exclude_tags": ["quiet"]}, ["prod"], True),
        ({"exclude_tags": ["quiet"]}, None, True),
        ({"exclude_tags": ["quiet", "lab"]}, ["prod", "lab"], False),
        ({"tags": ["prod"], "exclude_tags": ["quiet"]}, ["prod"], True),
        ({"tags": ["prod"], "exclude_tags": ["quiet"]}, ["prod", "quiet"], False),
        ({"exclude_tags": []}, ["quiet"], True),
    ],
)
def test_an_excluded_tag_leaves_a_check_out(
    filters: dict[str, list[str]], tags: list[str] | None, covered: bool
) -> None:
    check = SimpleNamespace(
        agent_id=uuid4(), check_type="http", display_name="web", tags=tags
    )
    read = AlertCoverageCoreService.filters({"check_filters": filters})

    assert AlertCoverageCoreService.matches(read, check) is covered


def test_the_summary_names_the_excluded_tags() -> None:
    assert CheckFilters(exclude_tags=["quiet", "lab"]).summary == "no tag of quiet, lab"
