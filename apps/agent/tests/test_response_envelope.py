"""The agent reads every successful answer of the server as the API's envelope.

Every success body of the JSON API is `{"data": <payload>}`; the agent reads the
payload (app.shared.agent_protocol.response_data) and refuses anything else, so
a proxy's page or an older server's bare body is never read as an answer.
"""

from __future__ import annotations

import pytest
from app.shared.agent_protocol import response_data


def test_the_payload_is_read_from_data() -> None:
    assert response_data({"data": {"checks": [], "interval": 60}}) == {
        "checks": [],
        "interval": 60,
    }


@pytest.mark.parametrize(
    "body",
    [
        {"checks": []},  # a bare body: a server from before the envelope
        {"data": None},
        {"data": ["not", "an", "object"]},
        {"error": "VALIDATION_ERROR", "message": "bad"},
        "<html>proxy error</html>",
        None,
    ],
)
def test_anything_but_the_envelope_around_an_object_is_refused(body: object) -> None:
    with pytest.raises(ValueError):
        response_data(body)
