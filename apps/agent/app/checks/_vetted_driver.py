"""Where a database driver's connections go: to an address the SSRF policy allows, of a
name looked up on the checks' own threads.

A driver given a name looks it up itself, on the event loop's default executor, where
the agent resolves its server, and connects to whatever that second lookup answers. So
the name is looked up here (`lookup_allowed_addresses`) and the driver dials an address
that lookup vetted, judged again as it is dialled, while TLS goes on checking the name.
"""

import asyncio
import socket
import ssl
from collections.abc import Awaitable, Callable
from typing import Any

from app.checks._ssrf_policy import (
    assert_ip_allowed,
    ip_allowed,
    lookup_allowed_addresses,
)


async def on_a_vetted_address[T](
    host: str, dial: Callable[[str, int], Awaitable[T]]
) -> T:
    """What `dial` gives for the first address of `host` that takes the connection, in
    the resolver's order. It is called with the address and how many are left to try,
    this one included.

    Raises:
        CheckConfigError: `host` cannot be resolved as written.
        SsrfBlockedError: It resolves, and the policy allows none of its addresses.
        OSError: It does not resolve, or the last address's failure; one in a TLS
            handshake at once, since the server was reached.
    """
    addresses = await lookup_allowed_addresses(host)
    last: OSError | None = None
    for tried, address in enumerate(addresses):
        # The server can change the policy while an earlier address is waited for.
        if not ip_allowed(address):
            continue
        try:
            return await dial(address, len(addresses) - tried)
        except ssl.SSLError:
            raise
        except OSError as e:
            last = e
    if last is None:
        for address in addresses:
            assert_ip_allowed(address)
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    raise last


class VettedLoop:
    """The running event loop, as asyncpg is given it: every TCP connection it asks for
    by name, each of several hosts and the one that cancels a query too, is opened by
    `on_a_vetted_address`. The addresses of a name share what is left of `seconds`, so
    one that never answers leaves time for the next. All else, a unix socket included, is
    the loop's own."""

    def __init__(self, seconds: float) -> None:
        self._loop = asyncio.get_running_loop()
        self._ends = self._loop.time() + seconds

    def __getattr__(self, name: str) -> Any:
        return getattr(self._loop, name)

    async def create_connection(
        self,
        protocol_factory: Callable[[], asyncio.BaseProtocol],
        host: str,
        port: int,
        *,
        ssl: ssl.SSLContext | None = None,
    ) -> tuple[asyncio.BaseTransport, asyncio.BaseProtocol]:
        """The loop's own, by the forms asyncpg uses."""

        async def dial(
            address: str, left: int
        ) -> tuple[asyncio.BaseTransport, asyncio.BaseProtocol]:
            # The last has all the time left, which the driver itself ends; so has any
            # dialled past it, to cancel a query.
            spare = self._ends - self._loop.time()
            async with asyncio.timeout(
                spare / left if left > 1 and spare > 0 else None
            ):
                return await self._loop.create_connection(
                    protocol_factory,
                    address,
                    port,
                    ssl=ssl,
                    server_hostname=host if ssl else None,
                )

        return await on_a_vetted_address(host, dial)
