"""A URL whose host cannot be read is the check's settings being wrong, never a
target with no host to vet."""

from __future__ import annotations

import pytest
from app.checks import _ssrf_policy
from app.checks.base import CheckConfigError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "target",
    ["http://[::1]x@169.254.169.254/latest", "postgresql://u:p@[::1/db"],
)
@pytest.mark.parametrize("database", [False, True])
def test_a_url_whose_host_cannot_be_read_is_refused(
    target: str, database: bool
) -> None:
    with pytest.raises(CheckConfigError):
        _ssrf_policy.assert_target_allowed(target, database=database)
