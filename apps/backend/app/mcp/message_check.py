"""Whether an MCP request body is a message this server answers, judged before the MCP
library reads it.

The library answers a message it cannot read with no word of why, leaves no trace of it
but a log line, and takes a name of any length. Judged here by the library's own types, so
what it would refuse is refused first: in words a client can read, which hold nothing of
what was sent, and with a name for the call's audit row.
"""

import json
from collections.abc import Container
from dataclasses import dataclass
from typing import Any, get_args

from mcp.types import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    ClientNotificationType,
    ClientRequestType,
    InitializeRequest,
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
)
from pydantic import BaseModel, ValidationError
from starlette.status import (
    HTTP_200_OK,
    HTTP_202_ACCEPTED,
    HTTP_400_BAD_REQUEST,
)

from app.mcp.authorization.registry import PROMPT_TOOLS
from app.mcp.resources import UNKNOWN, reading
from app.mcp.tools import HANDLERS

# The longest name of a tool or prompt, address of a resource, and id of a message. Ours
# are under 60 characters, and a client numbers its messages.
MAX_NAME = 256
MAX_ADDRESS = 2048
MAX_ID = 256


def _by_method(messages: Any) -> dict[str, type[BaseModel]]:
    """Each of the protocol's messages by the method that names it."""
    return {
        get_args(message.model_fields["method"].annotation)[0]: message
        for message in get_args(messages)
    }


_REQUESTS = _by_method(ClientRequestType)
_NOTIFICATIONS = _by_method(ClientNotificationType)
# A notification of a later protocol: taken and not acted on, as JSON-RPC has it.
_NOTIFICATION_PREFIX = "notifications/"

# What a message names, by its method: where, what that is called, how long it may be.
_NAMED: dict[str, tuple[str, str, int]] = {
    "tools/call": ("name", "tool name", MAX_NAME),
    "prompts/get": ("name", "prompt name", MAX_NAME),
    "resources/read": ("uri", "resource address", MAX_ADDRESS),
}
# The parts of a message a refusal may point at: any other is a caller's own word.
_PARTS = frozenset({"name", "arguments", "uri", "requestId", "protocolVersion"})

# What a message is audited as when it names nothing this server has.
UNREAD = "message:unread"
_UNKNOWN_METHOD = "message:unknown"
# The id of an answer to a message that has none to give back, as the library has it.
_NO_ID = "server-error"


@dataclass(frozen=True)
class Refusal:
    """Why a message is refused, and how: `reason` holds nothing of what was sent."""

    reason: str
    code: int
    status: int = HTTP_400_BAD_REQUEST
    request_id: str | int = _NO_ID

    def answer(self) -> dict[str, Any]:
        """The JSON-RPC error a client reads."""
        return {
            "jsonrpc": "2.0",
            "id": self.request_id,
            "error": {"code": self.code, "message": self.reason},
        }


@dataclass(frozen=True)
class Judged:
    """A message: the name its audit row goes under, and why it is refused, if it is."""

    audited_as: str
    refusal: Refusal | None = None


def judge(body: bytes, handled: Container[type]) -> Judged:
    """What `body` is to a server that has a handler for each of `handled`, the library's
    types of request."""
    try:
        raw = json.loads(body)
    except ValueError, RecursionError:
        # RecursionError: nested past what the parser follows. ValueError covers what is
        # no JSON, no text, and a number of more digits than Python reads.
        return Judged(UNREAD, Refusal("The body is not JSON", PARSE_ERROR))
    if isinstance(raw, list):
        reason = "Send each message in a request of its own, not in a list"
        return Judged(UNREAD, Refusal(reason, INVALID_REQUEST))
    try:
        message = JSONRPCMessage.model_validate(raw).root
    except ValueError, RecursionError:
        reason = "The body is not a JSON-RPC 2.0 message"
        return Judged(UNREAD, Refusal(reason, INVALID_REQUEST))
    if isinstance(message, JSONRPCRequest):
        return Judged(_audited_as(message), _refused_request(message, handled))
    if isinstance(message, JSONRPCNotification):
        return Judged(_audited_as(message), _refused_notification(message))
    reason = "This server asks a client nothing, so it takes no answer"
    return Judged(UNREAD, Refusal(reason, INVALID_REQUEST))


def _is_answerable(message_id: str | int) -> bool:
    """Whether an answer can carry the id back: a lone surrogate is no text to send."""
    try:
        str(message_id).encode()
    except UnicodeEncodeError:
        return False
    return True


def _refused_request(
    message: JSONRPCRequest, handled: Container[type]
) -> Refusal | None:
    if len(str(message.id)) > MAX_ID:
        reason = f"The message's id is longer than {MAX_ID} characters"
        return Refusal(reason, INVALID_REQUEST)
    if not _is_answerable(message.id):
        return Refusal("The message's id is not Unicode text", INVALID_REQUEST)

    def refused(reason: str, code: int = INVALID_PARAMS) -> Refusal:
        return Refusal(reason, code, HTTP_200_OK, message.id)

    form = _REQUESTS.get(message.method)
    # The library begins a session itself, with no handler of the server's.
    if form is None or not (form is InitializeRequest or form in handled):
        return refused("Method not found", METHOD_NOT_FOUND)
    named = _NAMED.get(message.method)
    if named is not None:
        where, what, longest = named
        given = (message.params or {}).get(where)
        if isinstance(given, str) and len(given) > longest:
            return refused(f"The {what} is longer than {longest} characters")
    misread = _misread(message, form)
    return refused(misread) if misread else None


def _refused_notification(message: JSONRPCNotification) -> Refusal | None:
    if message.method in _REQUESTS:
        reason = f"{message.method} needs an id, a whole number or text"
        return Refusal(reason, INVALID_REQUEST)
    form = _NOTIFICATIONS.get(message.method)
    if form is not None:
        misread = _misread(message, form)
        return Refusal(misread, INVALID_PARAMS) if misread else None
    reason = "The protocol has no such notification"
    later = message.method.startswith(_NOTIFICATION_PREFIX)
    status = HTTP_202_ACCEPTED if later else HTTP_400_BAD_REQUEST
    return Refusal(reason, INVALID_REQUEST, status)


def _misread(
    message: JSONRPCRequest | JSONRPCNotification, form: type[BaseModel]
) -> str | None:
    """Why the library would not read `message` as `form`; None when it would. It is
    written out and read again as the library does, which is where it refuses nesting past
    its depth."""
    try:
        form.model_validate(
            message.model_dump(by_alias=True, mode="json", exclude_none=True)
        )
    except ValidationError as exc:
        at = exc.errors(include_url=False, include_context=False, include_input=False)
        part = next((p for p in at[0]["loc"] if p in _PARTS), None)
        of = f": {part} is missing or of the wrong form" if part else ""
        return f"Invalid request parameters{of}"
    except ValueError, RecursionError:
        return "Invalid request parameters"
    return None


def _audited_as(message: JSONRPCRequest | JSONRPCNotification) -> str:
    """What `message` calls, when this server has it; else its method, when the protocol
    has it: never a word of the caller's own."""
    method = message.method
    where, _, longest = _NAMED.get(method, ("", "", 0))
    name = (message.params or {}).get(where)
    if isinstance(name, str) and len(name) <= longest:
        if method == "tools/call" and name in HANDLERS:
            return name
        if method == "prompts/get" and name in PROMPT_TOOLS:
            return f"prompt:{name}"
        if method == "resources/read" and (kind := reading(name).name) != UNKNOWN:
            return f"resource:{kind}"
    if method in _REQUESTS or method in _NOTIFICATIONS:
        return f"message:{method}"
    return _UNKNOWN_METHOD
