"""
MCP audit core service - the log of every tool call an AI agent makes over /mcp.

Arguments are kept with every credential masked, an address (a check's target,
connection string or nameserver) by its scheme, host and port alone and any other URL by
its scheme and host, each string cut to a length and the whole to `ROW_LENGTH`, and a
synthetic script, and whatever the tool's input schema does not name, by its size alone,
since the log is for seeing what an agent did, not for replaying it. Rows older than the
retention are pruned by the job purge task.
"""

import asyncio
import ipaddress
import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit_row_budget import (
    NOT_KEPT,
    is_not_kept_note,
    split_cut,
    within_row,
)
from app.core.datetime_utils import utc_now
from app.core.default_settings import DEFAULT_SETTINGS
from app.core.described_arguments import (
    Schema,
    described_arguments,
    is_size_alone,
)
from app.core.provider_config_mask import (
    HEADER_FIELDS,
    HIDDEN,
    URL_FIELDS,
    audited_provider_config,
    endpoint_origin,
)
from app.core.target_origin import target_origin
from app.core.telemetry import spanned
from app.crud.mcp_tool_call_crud import MCPToolCallCRUD
from app.models.enum_model import MCPDenialCode
from app.models.mcp_tool_call_model import MCPToolCall
from app.schemas.api_activity_schema import ActivityCaller, ActivityFilters, McpCallRow
from app.schemas.api_token_schema import ApiPrincipal
from app.services.core.settings_core_service import GENERATED_KEYS
from app.shared.credential_mask import (
    KeyNames,
    mask_credentials,
    mask_url_paths,
    names_a_secret,
)
from app.shared.request_settings import is_header_name

# How long a tool call stays in the audit log.
AUDIT_RETENTION = timedelta(days=90)
# The longest tool name the audit log keeps (the column's width); an agent may send any.
TOOL_NAME_LENGTH = 100
# The longest client name kept, by the MCP and admin API logs alike: enough to tell
# clients apart, never a payload.
USER_AGENT_LENGTH = 256
# How much of a longer one is masked: its headers can be megabytes, and masking runs on the
# event loop.
USER_AGENT_READ = 1024

# The longest argument string kept: a call can be a MiB, and what is kept is masked again
# each time a row is opened.
ARGUMENT_LENGTH = 4096
# Longer than this, a string is kept by its size alone: what decides how it is masked can
# lie past any cut, so a piece of it cannot be masked safely.
MASKED_LENGTH = 64 * 1024
# What a string already cut ends with, and the room it takes. A read keeps it as it is, so
# it says the length that was sent.
_CUT_NOTE = re.compile(r"\.\.\. <\d+ characters>\Z")
_NOTE_ROOM = 256
# Masking a large call takes seconds. Writes share one thread of their own, off the event
# loop and out of the default executor, which name lookups share. A read waits on neither:
# it holds a database connection while it masks what a row already bounds.
_MASKING = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-audit-mask")

# The one key of the arguments an interrupted call's row keeps (`log_interrupted_call`).
INTERRUPTED_KEY = "arguments_not_kept"

# The settings whose value is no secret, so a change to one is kept as it was made.
_PLAIN_SETTINGS = frozenset(entry["key"] for entry in DEFAULT_SETTINGS) - GENERATED_KEYS
# The arguments that say where a check connects.
_ADDRESSES = frozenset(
    {"connection_string", "connect_to", "nameserver", "target", "url"}
)

# What a URL, or a host written without its scheme, has and a lone token has not.
_NAMES_A_PLACE = re.compile(r"://|\.|:\d+\b")
# What a synthetic script is stored as: its size alone.
_SCRIPT_SIZE = re.compile(r"<\d+ characters>")


def masked_arguments(
    arguments: dict[str, Any], *, digest: bool = True
) -> dict[str, Any]:
    """A tool call's arguments as the audit log keeps them: every credential masked,
    keys included, every string under a key naming a secret hidden, a notification
    provider's config by its fields known to hold no secret, each string cut to
    `ARGUMENT_LENGTH`, a synthetic script by its size alone, and the whole to
    `ROW_LENGTH`, saying what was left out, with a `digest` of a list that lost entries.

    This can take a second over a MiB of short strings: callers on the event loop run it
    through `_audited_off_the_loop`.
    """
    names = KeyNames()
    secret_value = not _sets_a_plain_setting(arguments)
    return within_row(
        {
            names.of(key, _kept(key)): _masked(
                key, value, names, secret_value and key == "value"
            )
            for key, value in arguments.items()
        },
        digest=digest,
    )


def _sets_a_plain_setting(arguments: dict[str, Any]) -> bool:
    """Whether a call's `value` is a setting known to hold no secret. One that names a
    secret setting, a misspelt one or none can carry the secret, so it is hidden."""
    setting = arguments.get("setting")
    return isinstance(setting, str) and setting in _PLAIN_SETTINGS


def audited_arguments(
    arguments: dict[str, Any], input_schema: Schema
) -> dict[str, Any]:
    """A call's arguments as its row keeps them: what the tool's input schema names
    masked (`masked_arguments`), anything else by its name and size alone."""
    return masked_arguments(described_arguments(arguments, input_schema))


async def _audited_off_the_loop(
    arguments: dict[str, Any], input_schema: Schema
) -> dict[str, Any]:
    return await asyncio.get_running_loop().run_in_executor(
        _MASKING, audited_arguments, arguments, input_schema
    )


def _whole_tokens(text: str, limit: int) -> str:
    """`text` to at most `limit`, without the token the limit falls in: a secret cut in
    two no longer reads as one, so its first half would be shown."""
    if len(text) <= limit:
        return text
    parts = text[:limit].rsplit(None, 1)
    return parts[0] if len(parts) == 2 else ""


def _kept(text: str) -> str:
    """`text` as a row keeps it: storable, masked, each URL in it cut to its scheme and
    host (a path can be a token no pattern knows), at most `ARGUMENT_LENGTH`, saying how
    long it was."""
    storable = storable_text(text)
    if len(storable) <= ARGUMENT_LENGTH + _NOTE_ROOM and _CUT_NOTE.search(
        storable[-64:]
    ):
        return mask_url_paths(storable)
    if len(storable) > MASKED_LENGTH:
        return f"<{len(storable)} characters>"
    return _cut(mask_url_paths(storable), len(storable))


def _cut(masked: str, sent: int) -> str:
    """`masked` to at most `ARGUMENT_LENGTH`, saying it was `sent` characters."""
    if len(masked) <= ARGUMENT_LENGTH:
        return masked
    return f"{_whole_tokens(masked, ARGUMENT_LENGTH)}... <{sent} characters>"


def _kept_document(text: str) -> str:
    """JSON sent as text (a client that encodes an argument twice) as a row keeps it:
    masked as the structure it holds, so what a key hides stays hidden. Text that only
    looks like JSON cannot be read for its keys, and is kept by its size alone."""
    if len(text) > MASKED_LENGTH or _CUT_NOTE.search(text[-64:]):
        return _kept(text)
    try:
        decoded = json.loads(text)
        masked = _masked(None, decoded, KeyNames(), False)
    except ValueError, RecursionError:
        return f"<{len(text)} characters>" if '":' in text else _kept(text)
    # Never masked again as one text: a value's mask would run on into the JSON after it.
    shown = storable_text(text) if masked == decoded else json.dumps(masked)
    return _cut(shown, len(text))


def _kept_address(text: str) -> str:
    """A check's address as a row keeps it: where it points alone (`target_origin`),
    since a path can be a token no credential pattern knows."""
    if len(text) > MASKED_LENGTH or _SCRIPT_SIZE.fullmatch(text):
        return _kept(text)  # its size alone
    # One already cut is read without its note, which is no part of an address.
    address, note = split_cut(text)
    origin = mask_credentials(target_origin(storable_text(address)))
    return origin + note if note else _cut(origin, len(text))


def _kept_header(name: str) -> str:
    """A header's name as a row keeps it: by its size alone when it is none, since a
    whole line typed as the name holds the value."""
    if is_header_name(split_cut(name)[0]) or _SCRIPT_SIZE.fullmatch(name):
        return _kept(name)
    return f"<{len(name)} characters>"


def _kept_left_out(item: object) -> str:
    """What an entry says its export left out, as a row keeps it."""
    text = item if isinstance(item, str) else str(item)
    if text == "body" or _SCRIPT_SIZE.fullmatch(text) or is_not_kept_note(text):
        return text
    header = text.removeprefix("headers.")
    return f"headers.{_kept_header(header)}" if header != text else _sized(text)


def _kept_config(config: object) -> object:
    """A provider's config as a row keeps it, its note of what was left out with it."""
    shown = audited_provider_config(config)
    if isinstance(config, dict) and isinstance(shown, dict):
        note = config.get(NOT_KEPT)
        if is_not_kept_note(note):
            return shown | {NOT_KEPT: note}
    return shown


def _sized(text: str) -> str:
    return f"<{len(text)} characters>"


def _masked(key: object, value: object, names: KeyNames, hidden: bool) -> object:
    name = storable_text(key) if isinstance(key, str) else ""
    # A note stands last in a list or under its own name; anywhere else it is a value.
    is_note = is_not_kept_note(value) and (key is None or name.startswith(NOT_KEPT))
    if is_note or is_size_alone(value):
        return value
    if name == "script_code":
        # Masked again on read: a size already recorded is kept, not re-measured.
        if isinstance(value, str):
            if _SCRIPT_SIZE.fullmatch(value):
                return value
            return f"<{len(value)} characters>"
        return "<not text>"
    if name == "body" and isinstance(value, str):
        # What a check sends: any part of it can be a credential.
        return value if _SCRIPT_SIZE.fullmatch(value) else f"<{len(value)} characters>"
    if name == "config":
        value = _kept_config(value)
    elif name in URL_FIELDS:
        # Outside its config (a client that sent the fields unnested), still a URL
        # whose path can be the credential.
        value = endpoint_origin(value)
    elif name == "changes" and isinstance(value, str):
        # An object sent as JSON text: no key in it is read, so it is hidden whole.
        value = HIDDEN
    headers = name in HEADER_FIELDS or name == "headers"
    hidden = hidden or headers or names_a_secret(name)
    if isinstance(value, dict):
        keep = _kept_header if headers else _kept
        return {
            names.of(str(k), keep(str(k))): _masked(k, v, names, hidden)
            for k, v in value.items()
        }
    if name == "left_out" and isinstance(value, list):
        # Names alone: a line typed as one holds the value.
        return [_kept_left_out(item) for item in value]
    if isinstance(value, list):
        return [_masked(None, item, names, hidden) for item in value]
    if isinstance(value, str):
        if hidden and value:
            return HIDDEN
        if name == "url" and value and not _NAMES_A_PLACE.search(value):
            # What was pasted can be a URL's token alone, which would read as a host.
            return value if _SCRIPT_SIZE.fullmatch(value) else _sized(value)
        if name in _ADDRESSES:
            return _kept_address(value)
        if value.lstrip()[:1] in ("{", "["):
            return _kept_document(value)
        return _kept(value)
    if isinstance(value, float) and not math.isfinite(value):
        # JSON has no such number, and the column would refuse the whole row.
        value = str(value)
    # A number or flag under a key naming a secret is hidden as a string is: a
    # digits-only key or PIN sent as a JSON number is still the secret.
    return HIDDEN if hidden and value is not None else value


def storable_text(text: str) -> str:
    """`text` without what Postgres refuses in text and JSON: NUL characters and lone
    surrogates, either of which would lose the whole row."""
    without_nul = text.replace("\x00", "")
    if without_nul.isascii():
        return without_nul
    return without_nul.encode("utf-8", "ignore").decode("utf-8")


def storable_user_agent(user_agent: str | None) -> str | None:
    """`user_agent` as an audit row and the log keep it: any credential in it masked, then
    cut to `USER_AGENT_LENGTH`. Of one past `USER_AGENT_READ`, the whole words up to there
    are read, so no part of a credential cut in two is kept; its length alone, with none."""
    if not user_agent:
        return None
    read = _whole_tokens(user_agent, USER_AGENT_READ)
    if not read:
        return _sized(user_agent)
    # As a line of a log: a client's name holds a `;` as any sentence does.
    masked = mask_credentials(storable_text(read), log=True)
    return masked[:USER_AGENT_LENGTH]


def storable_address(value: str | None) -> str | None:
    """`value` when it is an IP address; None otherwise (no peer, a unix socket)."""
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


class MCPAuditCoreService:
    """Record and prune MCP tool calls."""

    @staticmethod
    @spanned()
    async def log_call(
        db: AsyncSession,
        *,
        principal: ApiPrincipal | None,
        tool_name: str,
        arguments: dict[str, Any],
        input_schema: Schema,
        success: bool,
        error_message: str | None,
        duration_ms: int,
        denial_code: MCPDenialCode | None,
        ip_address: str | None,
        user_agent: str | None,
    ) -> None:
        """Append one audit row for a call `principal` made of the tool whose
        arguments `input_schema` describes."""
        await MCPToolCallCRUD.log_call(
            db,
            user_id=principal.user.id if principal else None,
            api_token_id=principal.token_id if principal else None,
            tool_name=storable_text(tool_name)[:TOOL_NAME_LENGTH],
            arguments=await _audited_off_the_loop(arguments, input_schema),
            success=success,
            error_message=(_kept(error_message) if error_message else None),
            duration_ms=duration_ms,
            ip_address=storable_address(ip_address),
            user_agent=storable_user_agent(user_agent),
            denial_code=denial_code,
        )

    @staticmethod
    @spanned()
    async def log_interrupted_call(
        db: AsyncSession,
        *,
        principal: ApiPrincipal | None,
        tool_name: str,
        argument_count: int,
        success: bool,
        error_message: str | None,
        duration_ms: int,
        denial_code: MCPDenialCode | None,
        ip_address: str | None,
        user_agent: str | None,
    ) -> None:
        """Append the audit row of a call cancelled before its arguments were masked
        (the server stopping): its arguments are counted, never kept unmasked."""
        await MCPToolCallCRUD.log_call(
            db,
            user_id=principal.user.id if principal else None,
            api_token_id=principal.token_id if principal else None,
            tool_name=storable_text(tool_name)[:TOOL_NAME_LENGTH],
            arguments={
                INTERRUPTED_KEY: (
                    f"{argument_count} argument(s), not kept: the server stopped "
                    "before they were masked"
                )
            },
            success=success,
            error_message=(_kept(error_message) if error_message else None),
            duration_ms=duration_ms,
            ip_address=storable_address(ip_address),
            user_agent=storable_user_agent(user_agent),
            denial_code=denial_code,
        )

    @staticmethod
    @spanned()
    async def purge_expired(db: AsyncSession) -> int:
        """Delete the calls older than the retention; how many were deleted."""
        return await MCPToolCallCRUD.delete_older_than(db, utc_now() - AUDIT_RETENTION)

    # ── Reads (the activity screens) ──────────────────────────────────────────

    @staticmethod
    @spanned()
    async def list_calls(
        db: AsyncSession, filters: ActivityFilters, limit: int
    ) -> list[McpCallRow]:
        """The newest calls matching `filters` (one user's when `filters.user_id`),
        without their arguments, which only a single call's panel shows."""
        rows = await MCPToolCallCRUD.list_calls(
            db, window_start(filters.days), filters, limit
        )
        errors = [call.error_message for call, _, _ in rows]
        kept = await asyncio.to_thread(
            lambda: [_kept(error) if error else None for error in errors]
        )
        return [
            _row(call, username, token_name, {}, error)
            for (call, username, token_name), error in zip(rows, kept, strict=True)
        ]

    @staticmethod
    @spanned()
    async def get_call(db: AsyncSession, call_id: UUID) -> McpCallRow | None:
        """One call, its arguments masked again on the way out; None when none."""
        found = await MCPToolCallCRUD.get_call(db, call_id)
        if found is None:
            return None
        call, username, token_name = found
        # Cut first: a row from before rows had a budget can be a MiB, and masking one
        # takes seconds of a thread name lookups share, with this transaction open. No
        # digest is made here: what is cut is not masked yet by today's rules.
        arguments = await asyncio.to_thread(
            lambda: masked_arguments(
                within_row(call.arguments or {}, digest=False), digest=False
            )
        )
        error = call.error_message
        kept = _kept(error) if error else None
        return _row(call, username, token_name, arguments, kept)

    @staticmethod
    @spanned()
    async def tool_names(
        db: AsyncSession, days: int, user_id: UUID | None
    ) -> list[str]:
        """Every tool called in the window (by `user_id`'s tokens, when set)."""
        return list(await MCPToolCallCRUD.tool_names(db, window_start(days), user_id))

    @staticmethod
    @spanned()
    async def callers(db: AsyncSession, days: int) -> list[ActivityCaller]:
        """Each user and token pair with calls in the window."""
        return [
            ActivityCaller(
                user_id=user_id,
                username=username,
                api_token_id=token_id,
                token_name=token_name,
            )
            for user_id, username, token_id, token_name in await MCPToolCallCRUD.callers(
                db, window_start(days)
            )
        ]


def window_start(days: int) -> datetime:
    """When an activity window of `days` days opens."""
    return utc_now() - timedelta(days=days)


def _row(
    call: MCPToolCall,
    username: str | None,
    token_name: str | None,
    arguments: dict[str, Any],
    error_message: str | None,
) -> McpCallRow:
    return McpCallRow(
        id=call.id,
        created_at=call.created_at,
        user_id=call.user_id,
        username=username,
        api_token_id=call.api_token_id,
        token_name=token_name,
        tool_name=call.tool_name,
        success=call.success,
        denial_code=call.denial_code,
        error_message=error_message,
        duration_ms=call.duration_ms,
        ip_address=str(call.ip_address) if call.ip_address is not None else None,
        user_agent=storable_user_agent(call.user_agent),
        # Masked when written; masked again here, so a row written before a masking
        # rule existed never shows a credential.
        arguments=arguments,
    )
