"""What uvicorn hands a websocket handshake to, since no page or API here is one."""

import asyncio
from typing import Any, Protocol, runtime_checkable

_REFUSAL = b"HTTP/1.1 403 Forbidden\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"


@runtime_checkable
class _Writes(Protocol):
    """What is used of a transport. uvloop's own is no `asyncio.Transport`."""

    def write(self, data: bytes) -> None: ...

    def close(self) -> None: ...


class NoWebSocket(asyncio.Protocol):
    """Refuses the handshake and writes no line of it (`uvicorn.run(ws=)`).

    A handshake needs no sign-in. uvicorn's own protocol logs its address with the query,
    and at DEBUG its headers and cookies; `ws="none"` logs two warnings for each, one
    telling the operator to install a websocket library.
    """

    def __init__(self, **_uvicorn: Any) -> None:
        self._transport: _Writes | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if isinstance(transport, _Writes):
            self._transport = transport

    def data_received(self, _data: bytes) -> None:
        if self._transport is not None:
            self._transport.write(_REFUSAL)
            self._transport.close()
            self._transport = None
