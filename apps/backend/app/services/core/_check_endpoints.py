"""A check's endpoints as a create or an update stores them: a TCP check's port in
its target (`core.check_port`), a DNS check's nameserver one an agent can ask, a
MySQL check's URL holding no option it does not read (`shared.mysql_url`), and every
address vetted against the network protection settings (SSRF)."""

import asyncio
from collections.abc import Iterable, Mapping, MutableMapping
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_port import require_port_used, tcp_target
from app.core.check_target_validator import (
    CheckTargetBlockedError,
    validate_check_target,
)
from app.core.exceptions import ValidationException
from app.models.check_model import Check
from app.models.enum_model import DATABASE_CHECK_TYPES, CheckType, DnsRecordType
from app.schemas.check_schema import CheckCreate
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.dns_nameserver import nameserver_refusal
from app.shared.mysql_url import mysql_options_refusal
from app.shared.request_settings import ConnectTo

# What a dns check asks for when it names no record type: without one the agent
# cannot run it.
DEFAULT_RECORD_TYPE = DnsRecordType.A
# How long a request looks up the names of many checks, all told: a proxy gives it about
# a minute, and the checks are yet to be made.
LOOKUPS_SECONDS = 15.0
_LOOKUPS = ThreadPoolExecutor(max_workers=32, thread_name_prefix="many-checks-lookup")


def _require_askable(nameserver: str | None) -> None:
    """Refuse a nameserver no agent can ask (`app.shared.dns_nameserver`); none is
    the agent's default.

    Raises:
        ValidationException: It is no IP address. The message quotes nothing of it.
    """
    refusal = nameserver_refusal(nameserver) if nameserver else None
    if refusal:
        raise ValidationException(refusal)


def _settled_create(data: CheckCreate) -> CheckCreate:
    """`data` with a TCP check's port in its target, whichever way it was sent,
    and a DNS check's record type named.

    Raises:
        ValidationException: A TCP check with no port, or with two that differ,
            a `port` for a type that never reads one, or a DNS check's
            nameserver no agent can ask.
    """
    require_port_used(data.check_type, data.port)
    if data.check_type == CheckType.DNS:
        _require_askable(data.nameserver)
        if data.record_type is None:
            return data.model_copy(update={"record_type": DEFAULT_RECORD_TYPE})
    if data.check_type != CheckType.TCP:
        return data
    return data.model_copy(
        update={"target": tcp_target(data.target, data.port), "port": None}
    )


def _changes(sent: str | None, stored: str | None) -> bool:
    """Whether an edit changes a stored address: every form sends one back without
    the space an earlier release stored around it."""
    return (sent or "").strip(" ") != (stored or "").strip(" ")


def _settle_update(check: Check, update_data: MutableMapping[str, Any]) -> None:
    """Put a TCP check's port in the target `update_data` writes on `check`. A
    `port` sent alone takes the place of the one the stored target holds.

    A change that sends no port and leaves the type and the target as stored is
    not judged, so a check stored without a port is still edited; nor is a DNS
    check's nameserver sent back as it is stored.

    Raises:
        ValidationException: As `_settled_create`.
    """
    check_type = update_data.get("check_type") or check.check_type
    port = update_data.get("port")
    require_port_used(check_type, port)
    if check_type == CheckType.DNS:
        if _changes(update_data.get("nameserver"), check.nameserver):
            _require_askable(update_data.get("nameserver"))
        if not update_data.get("record_type", check.record_type):
            update_data["record_type"] = DEFAULT_RECORD_TYPE
    if check_type != CheckType.TCP:
        return
    sent = update_data.get("target")
    target = check.target if sent is None else sent
    if (
        port is None
        and not _changes(target, check.target)
        and check_type == check.check_type
    ):
        return
    # Only a tcp check's own target is one the agent has been reading as a tcp one.
    stored = sent is None and check.check_type == CheckType.TCP
    update_data["target"] = tcp_target(target, port, stored=stored)


def clone_endpoint(
    source: Check, overrides: Mapping[str, Any]
) -> tuple[str, int | None]:
    """The target and `port` a clone of `source` is made with. The source's
    target takes a TCP clone's port sent alone, as an edit's does; a DNS
    source's port goes to a DNS clone only.

    Raises:
        ValidationException: As `_settled_create`.
    """
    check_type = overrides.get("check_type", source.check_type)
    target = overrides.get("target", source.target)
    port = overrides.get("port")
    if check_type == source.check_type == CheckType.TCP and "target" not in overrides:
        return tcp_target(target, port, stored=True), None
    if "port" not in overrides and check_type == source.check_type == CheckType.DNS:
        port = source.port
    return target, port


def _dialled(connect_to: str | None) -> str | None:
    """`connect_to` as a URL of the host alone.

    Raises:
        ValidationException: It names no address and port.
    """
    if not connect_to:
        return None
    try:
        return f"http://{ConnectTo.parse(connect_to)}"
    except ValueError as e:
        raise ValidationException(str(e)) from None


async def vet_check_endpoints(
    db: AsyncSession,
    check_type: str,
    target: str | None,
    nameserver: str | None,
    connection_string: str | None,
    *,
    kept_connection_string: str | None = None,
    connect_to: str | None = None,
) -> None:
    """Validate every address a check connects to against the SSRF settings.

    A check reaches its target, a DNS check also its nameserver, a database check its
    connection string and an http or json check its `connect_to`; each is validated. An empty one
    is skipped. A database check's driver reads its connection string, or
    its target when it has none. An update judging only the target names the
    connection string the check keeps in `kept_connection_string`. The
    lookups run in a thread, and an address naming more than
    `shared.ssrf.MAX_TARGET_HOSTS` hosts is refused before any. The options of
    the URL a MySQL check's driver reads are judged with it.

    Raises:
        ValidationException: That URL holds an option the check does not read.
            The message quotes nothing of it.
        CheckTargetBlockedError: If any of them is blocked by SSRF protection
    """
    protection = await SettingsCoreService.get_network_protection(db)
    driver_check = check_type in DATABASE_CHECK_TYPES
    for endpoint, driver_reads in (
        (
            target,
            driver_check and not (connection_string or kept_connection_string),
        ),
        (nameserver, False),
        (connection_string, driver_check),
        # Dialled in place of the target's name, so judged as a target is.
        (_dialled(connect_to), False),
    ):
        if endpoint:
            if driver_reads and check_type == CheckType.MYSQL:
                refusal = mysql_options_refusal(endpoint)
                if refusal:
                    raise ValidationException(refusal)
            # Its lookups block, one host after another: off the event loop.
            await asyncio.to_thread(
                validate_check_target,
                endpoint,
                block_cloud_metadata=protection.block_cloud_metadata,
                block_private_networks=protection.block_private_networks,
                database=driver_reads,
            )


async def blocked_hosts(db: AsyncSession, hosts: Iterable[str]) -> dict[str, str]:
    """Those of `hosts` (names and addresses) that the SSRF settings let no check
    connect to, each with why. Many names are looked up at once, on threads of their
    own: a slow nameserver holds up nothing else.

    Raises:
        TimeoutError: The lookups took longer than LOOKUPS_SECONDS together.
    """
    protection = await SettingsCoreService.get_network_protection(db)
    loop = asyncio.get_running_loop()
    judged = {
        host: loop.run_in_executor(
            _LOOKUPS,
            partial(
                validate_check_target,
                host,
                block_cloud_metadata=protection.block_cloud_metadata,
                block_private_networks=protection.block_private_networks,
            ),
        )
        for host in dict.fromkeys(hosts)
    }
    # Those still waiting for a thread are cancelled with it.
    async with asyncio.timeout(LOOKUPS_SECONDS):
        refusals = await asyncio.gather(*judged.values(), return_exceptions=True)
    blocked: dict[str, str] = {}
    for host, refusal in zip(judged, refusals, strict=True):
        if isinstance(refusal, CheckTargetBlockedError):
            blocked[host] = refusal.message
        elif refusal is not None:
            raise refusal
    return blocked


async def vetted_create(
    db: AsyncSession, data: CheckCreate, *, looked_up: bool = False
) -> CheckCreate:
    """`data` as the check is stored: a TCP check's port in its target, and every
    address it connects to vetted, unless the caller did (`blocked_hosts`).

    Raises:
        ValidationException: As `_settled_create`.
        CheckTargetBlockedError: If any address is blocked by SSRF protection
    """
    data = _settled_create(data)
    if looked_up:
        return data
    await vet_check_endpoints(
        db,
        data.check_type,
        data.target,
        data.nameserver,
        data.connection_string,
        connect_to=data.connect_to,
    )
    return data


def endpoint_state(check: Check) -> tuple[str | None, ...]:
    """What `settle_changed_endpoints` reads of the stored check: two reads that
    agree on it vet the same way."""
    return (
        check.check_type,
        check.target,
        check.connection_string,
        check.nameserver,
        check.connect_to,
    )


async def settle_changed_endpoints(
    db: AsyncSession, check: Check, update_data: MutableMapping[str, Any]
) -> None:
    """Put a TCP check's port in the target `update_data` writes on `check`, then
    vet every address it changes, and any whose reading a change of type or a
    connection string coming or going decides. One left as it is stays out of
    it, so a stored address is no reason to refuse another edit.

    Raises:
        ValidationException: As `_settled_create`.
        CheckTargetBlockedError: If any of them is blocked by SSRF protection
    """
    _settle_update(check, update_data)
    check_type = update_data.get("check_type", check.check_type)
    target = update_data.get("target", check.target)
    connection_string = update_data.get("connection_string", check.connection_string)
    nameserver = update_data.get("nameserver")
    connect_to = update_data.get("connect_to")
    type_changes = check_type != check.check_type
    await vet_check_endpoints(
        db,
        check_type,
        (
            target
            if type_changes
            or _changes(target, check.target)
            or bool(connection_string) != bool(check.connection_string)
            else None
        ),
        (
            nameserver
            if type_changes or _changes(nameserver, check.nameserver)
            else None
        ),
        (
            connection_string
            if type_changes or _changes(connection_string, check.connection_string)
            else None
        ),
        kept_connection_string=connection_string,
        connect_to=(
            connect_to
            if type_changes or _changes(connect_to, check.connect_to)
            else None
        ),
    )
