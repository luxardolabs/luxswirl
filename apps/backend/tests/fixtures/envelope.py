"""Read a JSON answer of the API as its payload.

Every success of the JSON API is the envelope `{"data": <payload>}`
(app/schemas/envelope_schema.py); an error is `{"error", "message", "errors",
"request_id"}`. `api_body(resp)` is the payload of a success and the whole body of
anything else (an error, or a JSON route outside the API such as /health), so a
test reads `api_body(resp)["id"]` and `api_body(resp)["error"]` alike.
"""

from __future__ import annotations

from typing import Any


def api_body(response: Any) -> Any:
    """`response`'s JSON, unwrapped from the success envelope when it is one."""
    content = response.json()
    if isinstance(content, dict) and content.keys() == {"data"}:
        return content["data"]
    return content
