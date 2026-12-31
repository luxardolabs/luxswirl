"""A mail client whose connection opens only on an address an SSRF policy allows.

The mail server's name is resolved once, off the event loop, and the socket opens on an
address that lookup vetted, so a name that answers a safe address when it is judged and
the metadata address when a message is sent reaches nothing. TLS still checks the
certificate against the name: the client keeps it, and is given the socket.
"""

import asyncio
import socket
import time
from abc import abstractmethod
from typing import Any

import aiosmtplib


async def _open_socket(address: str, port: int) -> socket.socket:
    """A TCP connection to one resolved address."""
    loop = asyncio.get_running_loop()
    [(family, kind, protocol, _, where), *_] = socket.getaddrinfo(
        address,
        port,
        type=socket.SOCK_STREAM,
        flags=socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
    )
    opened = socket.socket(family, kind, protocol)
    try:
        opened.setblocking(False)
        await loop.sock_connect(opened, where)
    except BaseException:
        opened.close()
        raise
    return opened


class VettedSMTP(aiosmtplib.SMTP):
    """The library's client, its connection opened on an address `allowed` gives."""

    @abstractmethod
    async def allowed(self, host: str) -> list[str]:
        """The addresses of `host` the policy allows, looked up off the event loop."""

    async def _vetted_socket(
        self, host: str, port: int, timeout: float
    ) -> socket.socket:
        """A connection to the first address of `host` that answers, within `timeout`
        seconds in all; each address but the last gets its share of what is left, so a
        dead one leaves time for the next.

        Raises:
            Exception: What `allowed` raises when the policy refuses every address.
            SMTPConnectError: It has no address, or none takes the connection.
            SMTPConnectTimeoutError: None did in time.
        """
        ends = time.monotonic() + timeout
        try:
            async with asyncio.timeout(timeout):
                addresses = await self.allowed(host)
        except TimeoutError as e:
            raise aiosmtplib.SMTPConnectTimeoutError(
                "Timed out looking up the mail server"
            ) from e
        last: OSError = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        for tried, address in enumerate(addresses):
            share = (ends - time.monotonic()) / (len(addresses) - tried)
            try:
                async with asyncio.timeout(share):
                    return await _open_socket(address, port)
            except OSError as e:
                last = e
        if isinstance(last, TimeoutError):
            raise aiosmtplib.SMTPConnectTimeoutError(
                "Timed out connecting to the mail server"
            ) from last
        raise aiosmtplib.SMTPConnectError("Cannot connect to the mail server") from last

    async def connect(self, **settings: Any) -> aiosmtplib.SMTPResponse:
        """The library's own, on a socket already open: the name it was made with is
        what TLS checks the certificate against."""
        if self.hostname is None or self.port is None:
            raise ValueError("A mail client is made with its server's name and port")
        opened = await self._vetted_socket(
            self.hostname, self.port, self.timeout or 30.0
        )
        try:
            return await super().connect(**settings, port=None, sock=opened)
        except BaseException:
            opened.close()
            raise
