"""Fit a check result to the server's per-result limits before it is queued.

The server validates each result of a report on its own and skips one it
cannot store, so a value outside its schema loses that result; and a value JSON
cannot carry stops the whole report. Where the fix is harmless the agent makes it
here instead, for every result, as it is queued and again as a stored one is read
back for replay:

- what a target said can hold a NUL or a lone surrogate (`"\\ud800"` in its JSON),
  which no column holds and UTF-8 cannot encode: each is replaced by U+FFFD, in
  every string and key of the result, and any other value JSON cannot carry (an
  infinity, an object of a synthetic script) by null or its text (`sendable`);
- `error` longer than the server's 4,000 characters is truncated, ending in a
  marker that says so;
- `response_data` longer than 65,535 characters is truncated the same way;
- `http_status_code` outside 100-599 (a real server can answer 999) is sent as
  None, and the code itself goes into `metrics["http_status_code_raw"]`, so the
  result is stored and the odd code is still visible;
- `metrics` larger than 65,535 characters as compact JSON have every string in
  them cut to 4,000 characters (a synthetic check's traceback, a console log);
  metrics still too large (thousands of DNS records) are replaced by a note
  saying how large they were, keeping `http_status_code_raw`.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

# The server's CheckResultCreate limits.
MAX_ERROR_CHARS = 4000
MAX_RESPONSE_DATA_CHARS = 65535
MAX_METRICS_CHARS = 65535
HTTP_STATUS_MIN = 100
HTTP_STATUS_MAX = 599

# How long any one string inside over-large metrics is kept.
MAX_METRIC_STRING_CHARS = 4000

TRUNCATED_MARKER = "... [truncated]"

# How deep the server lets objects and arrays nest (its MAX_JSON_DEPTH, 64), less
# the levels of the result around its metrics.
MAX_DEPTH = 60
# Past any count or size; Python refuses to write an integer of thousands of digits.
_MAX_INTEGER_BITS = 1024
# The text no column can store: a NUL, and a surrogate with no other half.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def sendable(value: object, depth: int = 0) -> Any:
    """`value` as JSON the server can read and store: what cannot be is replaced,
    at any depth, so one odd value costs neither its result nor the report."""
    if isinstance(value, str):
        return _UNSTORABLE.sub("\ufffd", value)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if value.bit_length() <= _MAX_INTEGER_BITS else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict | list | tuple | set | frozenset):
        if depth >= MAX_DEPTH:
            return "[nested too deep]"
        if isinstance(value, dict):
            return {
                sendable(_text_of(key)): sendable(item, depth + 1)
                for key, item in value.items()
            }
        return [sendable(item, depth + 1) for item in value]
    return sendable(_text_of(value))


def _text_of(value: object) -> str:
    """What `value` says of itself; its type for one that cannot say."""
    if (
        isinstance(value, KeyError)
        and type(value).__str__ is KeyError.__str__
        and len(value.args) == 1
    ):
        # It quotes its key again, a form in which no mask would find a secret.
        value = value.args[0]
    try:
        return str(value)
    # swallowed-exceptions: an object a script returned whose own text fails is named by its type in the result
    except Exception:
        return f"[{type(value).__name__}]"


def json_body(value: object) -> bytes:
    """`value` as a request's JSON body.

    Raises:
        TypeError, ValueError, RecursionError: JSON or UTF-8 cannot carry it;
            never for what `sendable` returned.
    """
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text.encode()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - len(TRUNCATED_MARKER)] + TRUNCATED_MARKER


def _metrics_size(metrics: object) -> int:
    """The size as the server measures it: compact JSON."""
    return len(
        json.dumps(metrics, separators=(",", ":"), ensure_ascii=False, default=str)
    )


def _truncate_strings(value: object) -> object:
    if isinstance(value, str):
        return _truncate(value, MAX_METRIC_STRING_CHARS)
    if isinstance(value, dict):
        return {key: _truncate_strings(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_truncate_strings(item) for item in value]
    return value


def _fit_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    """`metrics` within MAX_METRICS_CHARS: as they are, strings cut, or a note."""
    original_size = _metrics_size(metrics)
    if original_size <= MAX_METRICS_CHARS:
        return metrics
    trimmed = {key: _truncate_strings(item) for key, item in metrics.items()}
    if _metrics_size(trimmed) <= MAX_METRICS_CHARS:
        return trimmed
    note: dict[str, Any] = {
        "metrics_truncated": True,
        "metrics_original_chars": original_size,
    }
    if "http_status_code_raw" in metrics:
        note["http_status_code_raw"] = metrics["http_status_code_raw"]
    return note


def fit_result(result: dict[str, Any]) -> dict[str, Any]:
    """`result` with its fields fitted to the server's limits (see the module).
    Fitting a fitted result changes nothing.

    Returns the same dict, changed in place, for chaining.
    """
    fitted = sendable(result)
    result.clear()
    result.update(fitted)

    error = result.get("error")
    if isinstance(error, str):
        result["error"] = _truncate(error, MAX_ERROR_CHARS)

    response_data = result.get("response_data")
    if isinstance(response_data, str):
        result["response_data"] = _truncate(response_data, MAX_RESPONSE_DATA_CHARS)

    status = result.get("http_status_code")
    if isinstance(status, int) and not HTTP_STATUS_MIN <= status <= HTTP_STATUS_MAX:
        result["http_status_code"] = None
        metrics = result.get("metrics")
        if not isinstance(metrics, dict):
            metrics = {}
            result["metrics"] = metrics
        metrics["http_status_code_raw"] = status

    metrics = result.get("metrics")
    if isinstance(metrics, dict):
        result["metrics"] = _fit_metrics(metrics)

    return result
