"""The MCP audit hides a number or flag under a key naming a secret as it
hides a string, when it writes a row and when it reads one back; the
viewer masking of metrics keeps its figures.
"""

import pytest
from app.services.core.mcp_audit_core_service import masked_arguments
from app.shared.credential_mask import mask_mapping


@pytest.mark.parametrize(
    "arguments",
    [
        {"api_key": 4815162342},
        {"config": {"secret": [9081726354]}},
        {"headers": {"X-Api-Key": 4815162342}},
        {"password": 4815162342.5},
    ],
    ids=str,
)
def test_a_number_under_a_secret_key_is_hidden(arguments: dict[str, object]) -> None:
    assert "4815162342" not in str(masked_arguments(arguments)) and (
        "9081726354" not in str(masked_arguments(arguments))
    ), masked_arguments(arguments)


def test_a_row_read_back_hides_it_too() -> None:
    stored = masked_arguments({"api_key": 4815162342})
    assert "4815162342" not in str(masked_arguments(stored)), stored


def test_metric_masking_keeps_its_figures() -> None:
    # Documents the shared helper's behaviour (figures kept on purpose).
    shown = mask_mapping({"api_key": 4815162342, "token_count": 3})
    assert shown == {"api_key": 4815162342, "token_count": 3}
