"""What every API test starts from."""

from __future__ import annotations

import pytest
from app.core import rate_limit


@pytest.fixture(autouse=True)
def _fresh_token_budgets() -> None:
    """No admin API request of another test counts against this one's tokens."""
    rate_limit.admin_token_calls.reset()
    rate_limit.admin_known_tokens.reset()
