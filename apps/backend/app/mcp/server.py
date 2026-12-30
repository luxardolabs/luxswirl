"""LuxSwirl MCP server — Streamable HTTP transport mounted on the app at /mcp.

Ported from LuxWX's app/mcp/server.py (itself LuxPM's), with these adaptations:

1. Auth validates the user's `lsw_` API token through ApiTokenCoreService, the same
   credential and the same checks as the admin API: unrevoked, unexpired, an active
   user who owes no password change. The token's user, role and scopes are the
   principal; there is no tenant, pack or station pin.
2. Some tools change data, so each tool call runs in a transaction of its own,
   committed BEFORE its result is handed to the transport: an agent told a change was
   made can rely on it, and a call that fails is rolled back whole. LuxWX's tools only
   read, and commit in the middleware after the response.
3. The audit row is written in a transaction of its own, so it can never undo a
   tool's change, nor a tool's failure lose the row.
4. An unexpected error reaches the agent as a fixed message, never its own text: a
   database error's text carries the statement and its parameters.
5. The SDK's own input validation is off: the gate runs first on every call, a
   refused call is answered FORBIDDEN before any schema of the tool is disclosed, and
   every call is audited. An argument the tool's schema does not name is refused here,
   once for every tool; the handlers validate the rest.
6. A request body is read whole, up to `MCP_MAX_BODY`, before the transport sees it
   (the SDK reads up to 4 MiB, and the audit masks all of it on one thread), and a
   token has at most `MCP_TOKEN_IN_FLIGHT` requests in flight, counted before the body
   is read: one caller's large calls are not held in memory, nor queued behind the
   audit, without limit. A call cancelled before its
   audit row is written (the server stopping) still writes one, shielded, with its
   arguments counted rather than kept.
7. A prompt and a resource (app/mcp/prompts.py, resources.py) are answered as a tool
   call is: gated by the tools they stand on, within the same budget, and audited as
   `prompt:<name>` and `resource:<name>`. The protocol has no failed result for them,
   so a refusal is a JSON-RPC error.
8. A message the SDK could not read is refused before it sees it (message_check.py): in
   words the client can read, and with an audit row. The SDK's own log lines are held to
   their place and the kind of error (app/core/library_log.py, set up in app/main.py).

TRANSACTION OWNERSHIP: no session is held across a request. Authentication, before
the body is read and again after it, stamps the token's `last_used_at` in its own
short transaction; `call_tool` owns each call's
(`worker_session`, the app's non-request owner). Tool handlers are CONSUMERS and
never commit. The streamable-HTTP GET (a server-to-client event stream) and DELETE
(ending a session) have no use in this stateless, JSON-only server and are refused.
"""

import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any
from uuid import UUID

import anyio
from mcp import McpError
from mcp.server import Server
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    CallToolResult,
    ErrorData,
    GetPromptResult,
    Prompt,
    PromptMessage,
    Resource,
    ResourceTemplate,
    TextContent,
    Tool,
)
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.status import (
    HTTP_202_ACCEPTED,
    HTTP_400_BAD_REQUEST,
    HTTP_404_NOT_FOUND,
    HTTP_500_INTERNAL_SERVER_ERROR,
    WS_1008_POLICY_VIOLATION,
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from app.core import rate_limit
from app.core.admin_openapi import ADMIN_API_PREFIX
from app.core.api_credential import bearer_value, refusal
from app.core.described_arguments import shown_name, unknown_name
from app.core.exceptions import LuxSwirlException, TokenScopeException
from app.core.request_helpers import client_ip_from_request, site_url_from_request
from app.db import worker_session
from app.mcp.authorization import (
    AuthorizationError,
    authorize_prompt,
    authorize_resource,
    authorize_tool_call,
    may_call,
    may_read_resource,
    may_use_prompt,
)
from app.mcp.authorization.registry import is_meta_tool
from app.mcp.context import (
    get_origin,
    get_principal,
    set_base_url,
    set_db,
    set_origin,
    set_principal,
)
from app.mcp.message_check import UNREAD, judge
from app.mcp.prompts import ALL_PROMPTS, WRITERS
from app.mcp.resources import RESOURCES, TEMPLATES, reading
from app.mcp.tools import ALL_TOOLS, HANDLERS, ToolAnswer, ToolError, ToolHandler
from app.mcp.validators import MCPValidationError
from app.models.enum_model import MCPDenialCode
from app.schemas.api_token_schema import ApiPrincipal
from app.services.core.api_token_core_service import TOKEN_PREFIX, ApiTokenCoreService
from app.services.core.mcp_audit_core_service import MCPAuditCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.mcp.server")


# What an agent reads when a tool fails in a way it cannot correct: the error's own
# text stays in the server log.
_INTERNAL_ERROR = "Error: the tool failed; the server log has the details"

# How many unknown arguments a refusal names, and how much of each name.
_NAMES_SHOWN = 5

# The largest request body read. One check's settings never come near it, and an import
# holds about 1,800 checks as exported; a larger one is sent in several calls.
MCP_MAX_BODY = 1024 * 1024
# The most requests one token may have in flight at once; a request over it is 429.
MCP_TOKEN_IN_FLIGHT = 4
# Each token's requests in flight, in this process.
in_flight: Counter[UUID] = Counter()

# What a client reads as it connects.
_INSTRUCTIONS = (
    "LuxSwirl monitors hosts and services: its agents run checks and report to this "
    "server. Call whoami first: it says what this token may do. The same operations "
    f"are a REST API on this server's own host, under {ADMIN_API_PREFIX}, with this "
    "same API token; whoami gives the address of its OpenAPI document. The prompts are "
    "ready-made questions for the person, and the resources documents to attach: "
    "luxswirl://fleet-health, luxswirl://checks/{check_id} and "
    "luxswirl://status-pages/{status_page_id}."
)

mcp_server = Server("luxswirl", instructions=_INSTRUCTIONS)

# What each tool's arguments are: the audit keeps no value a schema does not name. A
# name no tool has names no argument.
INPUT_SCHEMAS = {tool.name: tool.inputSchema for tool in ALL_TOOLS}
# Each prompt's arguments in the same form: all are text.
_PROMPT_SCHEMAS: dict[str, dict[str, Any]] = {
    prompt.name: {
        "properties": {
            argument.name: {"type": "string"} for argument in prompt.arguments or ()
        }
    }
    for prompt in ALL_PROMPTS
}
# Everything a call is audited as that this server has. A name it does not have is the
# caller's own word: a log line says `_UNKNOWN_NAME` in its place, and the answer and the
# audit row show it cut and masked (`unknown_name`).
_HAD = frozenset(
    {
        *INPUT_SCHEMAS,
        *(f"prompt:{name}" for name in _PROMPT_SCHEMAS),
        *(f"resource:{name}" for name in (*RESOURCES, *TEMPLATES)),
    }
)
_UNKNOWN_NAME = "unknown"
# The protocol's own code for a resource that is not there.
_RESOURCE_NOT_FOUND = -32002


@mcp_server.list_tools()
async def list_tools() -> list[Tool]:
    """Show only the tools this token can actually call — role and scope gated.

    Hiding beats returning FORBIDDEN — it keeps the agent's prompt free of operations
    it can never successfully call. Failure is CLOSED: with no auth context, only
    meta tools are listed.
    """
    principal = get_principal()
    if principal is None:
        return [tool for tool in ALL_TOOLS if is_meta_tool(tool.name)]
    return [tool for tool in ALL_TOOLS if may_call(principal, tool.name)]


def _error_result(message: str) -> CallToolResult:
    """A failed tool call: the message the agent reads, plus the flag the client checks.

    One helper so every failure path in `call_tool` carries the flag: the SDK reports a
    returned content list as a success, whatever its text says.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=message)], isError=True
    )


class _ToolFailed(Exception):
    """A call's failure, carrying what the agent reads, what the audit keeps, and the
    JSON-RPC code a prompt or resource, which has no failed result, is refused with."""

    def __init__(
        self, reply: str, error_message: str, code: int = INVALID_PARAMS
    ) -> None:
        super().__init__(error_message)
        self.reply = reply
        self.error_message = error_message
        self.code = code


@mcp_server.call_tool(validate_input=False)
async def call_tool(
    name: str, arguments: dict[str, Any]
) -> ToolAnswer | CallToolResult:
    """Authorize, then dispatch in a transaction of its own, then audit the outcome.

    AUTHORIZATION HAPPENS HERE, once, before any handler runs. Handlers are consumers:
    the core services they call keep their own rules (the synthetic-check rule, the
    viewer's masking), but they do not decide whether the call is permitted.

    The call's transaction is committed before its result is returned, so the SDK
    never sends a success the database did not keep. FAILURES RETURN
    `CallToolResult(isError=True)`, NOT a bare content list, so the audit trail and the
    client agree on what failed.
    """
    input_schema = INPUT_SCHEMAS.get(name, {})

    async def run(principal: ApiPrincipal) -> ToolAnswer:
        authorize_tool_call(principal=principal, tool_name=name)
        # Looked up AFTER authorization so an unregistered/unauthorized name is answered
        # by the gate, not by a "no such tool" that would confirm what does exist.
        handler = HANDLERS.get(name)
        if handler is None:
            raise RuntimeError(f"Tool {name} is registered but has no handler")
        _refuse_unknown_arguments(name, arguments, input_schema)
        return await _run(handler, arguments)

    try:
        shown = name if name in INPUT_SCHEMAS else unknown_name(name)
        return await _answered(shown, arguments, input_schema, run)
    except _ToolFailed as exc:
        return _error_result(exc.reply)


async def _answered[T](
    tool_name: str,
    arguments: dict[str, Any],
    input_schema: Mapping[str, Any],
    run: Callable[[ApiPrincipal], Awaitable[T]],
) -> T:
    """What `run` answers the caller, audited as `tool_name` however it ends.

    `run` authorizes the call before anything else. Every failure leaves as a
    `_ToolFailed`, so none carries its own text to the agent.
    """
    start = time.monotonic()
    logged_name = tool_name if tool_name in _HAD else _UNKNOWN_NAME
    success = True
    error_message: str | None = None
    denial_code: MCPDenialCode | None = None
    principal = get_principal()

    try:
        if principal is None:
            raise RuntimeError("principal missing from MCP context")
        return await run(principal)
    except AuthorizationError as exc:
        success = False
        error_message = f"{exc.code}: {exc.message}"
        denial_code = exc.code
        logger.info(
            "MCP authorization denied",
            extra={
                "tool": logged_name,
                "code": str(exc.code),
                "required": exc.required_scope,
            },
        )
        raise _ToolFailed(
            f"FORBIDDEN: {exc.message}", error_message, INVALID_REQUEST
        ) from exc
    except _ToolFailed as exc:
        success = False
        error_message = exc.error_message
        raise
    except Exception as exc:
        success = False
        error_message = type(exc).__name__
        logger.exception("MCP tool error", extra={"tool": logged_name})
        raise _ToolFailed(_INTERNAL_ERROR, error_message, INTERNAL_ERROR) from exc
    except anyio.get_cancelled_exc_class():
        # The server stopping: what the call had not committed is rolled back.
        success = False
        error_message = "Cut off before it answered"
        raise
    finally:
        await _audit(
            tool_name,
            arguments,
            input_schema,
            success,
            error_message,
            denial_code,
            start,
        )


@mcp_server.list_prompts()
async def list_prompts() -> list[Prompt]:
    """The prompts whose every tool this token may call; none with no auth context."""
    principal = get_principal()
    if principal is None:
        return []
    return [prompt for prompt in ALL_PROMPTS if may_use_prompt(principal, prompt.name)]


@mcp_server.get_prompt()
async def get_prompt(name: str, arguments: dict[str, str] | None) -> GetPromptResult:
    """The prompt's text, written for the arguments the person gave."""
    given = arguments or {}
    input_schema = _PROMPT_SCHEMAS.get(name, {})

    async def run(principal: ApiPrincipal) -> GetPromptResult:
        authorize_prompt(principal=principal, name=name)
        _refuse_unknown_arguments(name, given, input_schema)
        try:
            text = WRITERS[name](given)
        except MCPValidationError as exc:
            raise _ToolFailed(f"Error: {exc}", str(exc)) from exc
        return GetPromptResult(
            messages=[
                PromptMessage(role="user", content=TextContent(type="text", text=text))
            ]
        )

    try:
        shown = name if name in _PROMPT_SCHEMAS else unknown_name(name)
        return await _answered(f"prompt:{shown}", given, input_schema, run)
    except _ToolFailed as exc:
        raise McpError(ErrorData(code=exc.code, message=exc.reply)) from exc


@mcp_server.list_resources()
async def list_resources() -> list[Resource]:
    """The resources with one address that this token may read."""
    principal = get_principal()
    if principal is None:
        return []
    return [
        resource
        for name, resource in RESOURCES.items()
        if may_read_resource(principal, name)
    ]


@mcp_server.list_resource_templates()
async def list_resource_templates() -> list[ResourceTemplate]:
    """The resources read by an id that this token may read."""
    principal = get_principal()
    if principal is None:
        return []
    return [
        template
        for name, template in TEMPLATES.items()
        if may_read_resource(principal, name)
    ]


@mcp_server.read_resource()
async def read_resource(uri: AnyUrl) -> Iterable[ReadResourceContents]:
    """The document at `uri`: what the tool it stands on answers this token."""
    asked = reading(str(uri))

    async def run(principal: ApiPrincipal) -> ToolAnswer:
        authorize_resource(principal=principal, name=asked.name)
        return await _run(asked.reader, asked.arguments)

    try:
        answer = await _answered(
            f"resource:{asked.name}", asked.arguments, asked.schema, run
        )
    except _ToolFailed as exc:
        raise McpError(ErrorData(code=exc.code, message=exc.reply)) from exc
    return [
        ReadResourceContents(content=part.text, mime_type="application/json")
        for part in answer
        if isinstance(part, TextContent)
    ]


def _refuse_unknown_arguments(
    tool_name: str, arguments: Mapping[str, Any], input_schema: Mapping[str, Any]
) -> None:
    """Refuse a call holding an argument its tool's input schema does not name, before
    the handler runs: a handler reads only the arguments it knows, so one misnamed or
    misplaced would be dropped, and the call answered as if it had been followed."""
    known = input_schema.get("properties", {})
    unknown = [name for name in arguments if name not in known]
    if not unknown:
        return
    named = ", ".join(repr(shown_name(name)) for name in unknown[:_NAMES_SHOWN])
    more = len(unknown) - _NAMES_SHOWN
    required = input_schema.get("required", [])
    takes = [f"{name} (required)" if name in required else name for name in known]
    message = (
        f"Unknown argument: {named}{f' and {more} more' if more > 0 else ''}. "
        f"{tool_name} takes: {', '.join(takes) or 'no arguments'}"
    )
    raise _ToolFailed(f"Error: {message}", message)


async def _run(handler: ToolHandler, arguments: dict[str, Any]) -> ToolAnswer:
    """Run a handler in a transaction of its own: committed on success, before the
    result leaves; rolled back whole on any failure, and when the token or its user's
    role ended while it ran."""
    try:
        async with worker_session() as db:
            principal = get_principal()
            if principal is not None:
                ApiTokenCoreService.hold_to_token(db, principal)
            set_db(db)
            return await handler(arguments)
    except (ToolError, MCPValidationError) as exc:
        # Expected, agent-correctable failures (a bad id, an unknown field).
        raise _ToolFailed(f"Error: {exc}", str(exc)) from exc
    except TokenScopeException as exc:
        # A scope only the stored data showed the call needs: denied as the gate denies.
        raise AuthorizationError(
            MCPDenialCode.SCOPE_INSUFFICIENT,
            exc.message,
            required_scope=exc.required_scope,
        ) from exc
    except LuxSwirlException as exc:
        # The core's own refusals (not found, invalid, not allowed, a target the SSRF
        # protection blocks, a script the AST validation refuses): written for users.
        gone = exc.status_code == HTTP_404_NOT_FOUND
        raise _ToolFailed(
            f"Error: {exc.message}",
            exc.message,
            _RESOURCE_NOT_FOUND if gone else INVALID_PARAMS,
        ) from exc


async def _audit(
    tool_name: str,
    arguments: dict[str, Any],
    input_schema: Mapping[str, Any],
    success: bool,
    error_message: str | None,
    denial_code: MCPDenialCode | None,
    start: float,
) -> None:
    """Record the call, in a transaction of its own. Best-effort: an audit failure is
    logged and never replaces the tool's answer or touches its change.

    Cancelled before the row is written (the server stopping while the row waits for
    the masking thread), the row is still written, shielded from the cancellation,
    with the arguments counted, not kept: a committed change is never left unaudited.
    """
    ip_address, user_agent = get_origin()
    principal = get_principal()
    logged_name = tool_name if tool_name in _HAD else _UNKNOWN_NAME
    try:
        async with worker_session() as audit_db:
            await MCPAuditCoreService.log_call(
                audit_db,
                principal=principal,
                tool_name=tool_name,
                arguments=arguments,
                input_schema=input_schema,
                success=success,
                error_message=error_message,
                duration_ms=int((time.monotonic() - start) * 1000),
                denial_code=denial_code,
                ip_address=ip_address,
                user_agent=user_agent,
            )
    except anyio.get_cancelled_exc_class():
        with anyio.CancelScope(shield=True):
            try:
                async with worker_session() as audit_db:
                    await MCPAuditCoreService.log_interrupted_call(
                        audit_db,
                        principal=principal,
                        tool_name=tool_name,
                        argument_count=len(arguments),
                        success=success,
                        error_message=error_message,
                        duration_ms=int((time.monotonic() - start) * 1000),
                        denial_code=denial_code,
                        ip_address=ip_address,
                        user_agent=user_agent,
                    )
            except Exception:
                logger.exception(
                    "Failed to log an interrupted MCP tool call",
                    extra={"tool": logged_name},
                )
        raise
    except Exception:
        logger.exception("Failed to log MCP tool call", extra={"tool": logged_name})


def _calling(principal: ApiPrincipal, client_ip: str, request: Request) -> None:
    """Whose request this is and where it came from, for its tools and its audit row."""
    set_principal(principal)
    # The proxy-aware resolver the rate limiter uses: X-Forwarded-For is only honored
    # when the peer is a trusted proxy, so a caller cannot forge it.
    set_origin(client_ip, request.headers.get("user-agent"))
    set_base_url(site_url_from_request(request))


async def _audit_refused(audited_as: str, reason: str, start: float) -> None:
    """The row of a message that called nothing: what it named and why it was refused,
    none of what it held."""
    await _audit(audited_as, {}, {}, False, f"Not read: {reason}", None, start)


async def _read_body(receive: Receive) -> tuple[list[Message], bool]:
    """The request's messages, read until its body ends or passes `MCP_MAX_BODY`;
    whether it stayed within the limit."""
    messages: list[Message] = []
    size = 0
    while True:
        message = await receive()
        messages.append(message)
        if message["type"] != "http.request":
            return messages, True  # a disconnect: the transport sees it as sent
        size += len(message.get("body", b""))
        if size > MCP_MAX_BODY:
            return messages, False
        if not message.get("more_body", False):
            return messages, True


def _replaying(messages: list[Message], receive: Receive) -> Receive:
    """A receive that hands out `messages` first, then the connection's own."""
    pending = list(messages)

    async def replay() -> Message:
        if pending:
            return pending.pop(0)
        return await receive()

    return replay


# The failed-credential limiter's name for this surface.
_MCP_AUTH_SURFACE = "mcp-auth"
# The per-token call limit's name for this surface.
_MCP_TOKEN_CALLS_SURFACE = "mcp-token-calls"
# The streamable-HTTP methods this stateless, JSON-only server answers.
_METHODS = frozenset({"POST"})


def _unauthorized(request: Request) -> JSONResponse:
    """The 401 of a request no API token authenticated: it says whether one was sent
    (`refusal`), with the challenge RFC 6750 §3 asks for: `invalid_token` when a
    credential came with the request, no error code when none did."""
    authorization = request.headers.get("authorization")
    sent = bearer_value(authorization) or request.headers.get("x-api-key", "").strip()
    challenge = 'Bearer realm="luxswirl-mcp"'
    if sent:
        challenge += (
            ', error="invalid_token", '
            'error_description="The API token is invalid, revoked or expired"'
        )
    return JSONResponse(
        {"error": refusal(authorization, sent)},
        status_code=401,
        headers={"WWW-Authenticate": challenge},
    )


class MCPAuthMiddleware:
    """ASGI middleware authenticating MCP requests by the user's `lsw_` API token.

    Holds no database session across the request: authentication runs in its own
    short transaction, and each tool call opens its own in `call_tool`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            # The transport speaks HTTP only, and a Request is built of an http
            # scope alone: a websocket handshake is closed as a policy refusal.
            await WebSocketClose(code=WS_1008_POLICY_VIOLATION)(scope, receive, send)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.monotonic()
        request = Request(scope)

        # 404 the OAuth discovery/registration probes that reach the /mcp mount. MCP
        # clients probe these before falling back to header auth — a 401 here would
        # kick them into an OAuth flow we don't implement. Ported verbatim.
        path = request.url.path
        if "/.well-known/" in path or path.rstrip("/").endswith("/register"):
            response = JSONResponse({"error": "not_found"}, status_code=404)
            await response(scope, receive, send)
            return

        if request.method not in _METHODS:
            response = JSONResponse(
                {"error": "Method not allowed: this server answers POST only"},
                status_code=405,
                headers={"Allow": "POST"},
            )
            await response(scope, receive, send)
            return

        token = self._extract_token(request)
        if not token:
            # What was sent, if anything, is no API token by its form alone, so
            # nothing is looked up.
            await _unauthorized(request)(scope, receive, send)
            return

        client_ip = client_ip_from_request(request)
        principal = await self._authenticated(token, client_ip)
        if isinstance(principal, int):
            response = JSONResponse(
                {"error": "Too many authentication attempts"},
                status_code=429,
                headers={"Retry-After": str(principal)},
            )
            await response(scope, receive, send)
            return
        if principal is None:
            # Deliberately indistinguishable across unknown/revoked/expired/inactive
            # user — don't help an attacker enumerate valid tokens.
            await _unauthorized(request)(scope, receive, send)
            return

        # The token's own call budget: caps what a leaked token can pull.
        retry_after = rate_limit.mcp_token_calls.retry_after(
            _MCP_TOKEN_CALLS_SURFACE, str(principal.token_id)
        )
        if retry_after is not None:
            logger.info(
                "MCP request refused: token over its call limit",
                extra={"token_id": str(principal.token_id)},
            )
            response = JSONResponse(
                {"error": "Too many requests for this API token"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
            await response(scope, receive, send)
            return

        # The token's room, taken before any of the body is read: a client may hold a
        # body back for as long as it likes, and each one held is memory.
        token_id = principal.token_id
        if in_flight[token_id] >= MCP_TOKEN_IN_FLIGHT:
            logger.info(
                "MCP request refused: token has too many requests in flight",
                extra={"token_id": str(token_id)},
            )
            response = JSONResponse(
                {"error": "Too many requests in flight for this API token"},
                status_code=429,
                headers={"Retry-After": "1"},
            )
            await response(scope, receive, send)
            return
        in_flight[token_id] += 1
        try:
            _calling(principal, client_ip, request)
            await self._answer(request, token, client_ip, start, receive, send)
        finally:
            in_flight[token_id] -= 1
            if in_flight[token_id] <= 0:
                del in_flight[token_id]

    async def _answer(
        self,
        request: Request,
        token: str,
        client_ip: str,
        start: float,
        receive: Receive,
        send: Send,
    ) -> None:
        """Read the body, judge the token again, and hand the request on."""
        scope = request.scope
        # A body is refused by its declared length before any of it is read, and by
        # what arrives past the limit when it declares none or lies.
        declared = request.headers.get("content-length", "")
        within = not (declared.isdigit() and int(declared) > MCP_MAX_BODY)
        messages: list[Message] = []
        if within:
            messages, within = await _read_body(receive)
        if not within:
            reason = f"The body is over {MCP_MAX_BODY} bytes"
            await _audit_refused(UNREAD, reason, start)
            response = JSONResponse(
                {
                    "error": (
                        f"Request body larger than {MCP_MAX_BODY} bytes: "
                        "send fewer items in each call"
                    )
                },
                status_code=413,
            )
            await response(scope, receive, send)
            return

        # Judged again now that the body is in: the token may have been revoked, or
        # its user demoted or disabled, while the client held it back.
        principal = await self._looked_up(token)
        if principal is None:
            self._refuse_known(token, client_ip)
            await _unauthorized(request)(scope, receive, send)
            return

        _calling(principal, client_ip, request)
        if messages[-1]["type"] != "http.request":
            # The client is gone: there is no message, and nobody to answer.
            await self.app(scope, _replaying(messages, receive), send)
            return
        await self._hand_on(scope, messages, start, receive, send)

    async def _hand_on(
        self,
        scope: Scope,
        messages: list[Message],
        start: float,
        receive: Receive,
        send: Send,
    ) -> None:
        """Answer a message the library could not read, and hand it any other. One
        refused, here or by the library's transport (a content type it does not take),
        leaves an audit row as a refused call does, timed from `start`, when the request
        came in: one a request, so within the token's budget."""
        body = b"".join(message.get("body", b"") for message in messages)
        judged = judge(body, mcp_server.request_handlers)
        refusal = judged.refusal
        if refusal is not None:
            await _audit_refused(judged.audited_as, refusal.reason, start)
            response = (
                Response(status_code=refusal.status)
                if refusal.status == HTTP_202_ACCEPTED
                else JSONResponse(refusal.answer(), status_code=refusal.status)
            )
            await response(scope, receive, send)
            return

        answered = HTTP_202_ACCEPTED

        async def watched(message: Message) -> None:
            nonlocal answered
            if message["type"] == "http.response.start":
                answered = message["status"]
            await send(message)

        await self.app(scope, _replaying(messages, receive), watched)
        # A 500 is no refusal: the message was taken, and the server stopped before it was
        # answered. A call among them has left its own row.
        if HTTP_400_BAD_REQUEST <= answered < HTTP_500_INTERNAL_SERVER_ERROR:
            await _audit_refused(judged.audited_as, f"HTTP {answered}", start)

    @staticmethod
    async def _authenticated(token: str, client_ip: str) -> ApiPrincipal | int | None:
        """Who the token acts as, None when it is refused, or the seconds to wait.

        A client that has presented too many refused tokens this minute is refused
        before its token is looked up; only a refused token counts against it, so
        valid tokens from a shared address never do (FLEET-RATE-LIMIT-STANDARD §3).
        The lookup holds room in the limit until it is answered, so wrong tokens sent
        at once are held to it as those sent in turn are. A token let through before
        is no guess: it neither waits for room nor stops at a spent limit.
        """
        known_tokens = rate_limit.mcp_known_tokens
        async with known_tokens.use(token) as known:
            if known:
                principal = await MCPAuthMiddleware._looked_up(token)
                if principal is None:
                    MCPAuthMiddleware._refuse_known(token, client_ip)
                else:
                    known_tokens.add(token, principal.user.id)
                return principal
        attempt = await rate_limit.credential_attempts.reserve(
            _MCP_AUTH_SURFACE, client_ip
        )
        if isinstance(attempt, int):
            return attempt
        refused = False
        try:
            principal = await MCPAuthMiddleware._looked_up(token)
            refused = principal is None
        finally:
            attempt.settle(refused=refused)
        if principal is not None:
            known_tokens.add(token, principal.user.id)
        return principal

    @staticmethod
    async def _looked_up(token: str) -> ApiPrincipal | None:
        """Who the token acts as now, in a short transaction of its own: the
        last_used_at stamp is committed, so no row lock on the token outlives it."""
        async with worker_session() as db:
            return await ApiTokenCoreService.authenticate(db, token)

    @staticmethod
    def _refuse_known(token: str, client_ip: str) -> None:
        """Count the refusal of a token let through before, which held no room in the
        limit, and hold its next use to the limit as any wrong one."""
        rate_limit.mcp_known_tokens.forget(token)
        rate_limit.credential_attempts.count(_MCP_AUTH_SURFACE, client_ip)

    @staticmethod
    def _extract_token(request: Request) -> str | None:
        """Pull the token from Authorization: Bearer or X-API-Key.

        Both are accepted because MCP clients differ in which they send. Only tokens
        carrying our prefix are returned, so a session cookie value can never be
        mistaken for one.
        """
        value = bearer_value(request.headers.get("authorization"))
        if value.startswith(TOKEN_PREFIX):
            return value

        api_key = request.headers.get("x-api-key", "").strip()
        if api_key.startswith(TOKEN_PREFIX):
            return api_key

        return None


# Started/stopped by the app lifespan (app/main.py).
mcp_session_manager = StreamableHTTPSessionManager(
    app=mcp_server,
    json_response=True,
    stateless=True,
)


def create_mcp_app() -> ASGIApp:
    """Create the MCP Streamable HTTP ASGI app wrapped in auth middleware."""
    return MCPAuthMiddleware(StreamableHTTPASGIApp(mcp_session_manager))
