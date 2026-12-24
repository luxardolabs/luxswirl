"""The limits a database's answer is read within.

A database driver holds an answer, or at the least a whole row of it, before the check
sees any, so a hostile or compromised server, or a query without its `WHERE`, could
fill the agent's memory. The bytes are counted before the driver gets them: past
`MAX_ANSWER_BYTES`, or `MAX_ANSWER_ROWS` rows, the connection is dropped and the check
fails by name. A row is held to the bytes alone: one of 16 MiB is read whole, and costs
the agent a few times its size while it is decoded.
"""

import asyncio
import struct
from collections.abc import Callable, Iterator
from contextlib import contextmanager

MAX_ANSWER_BYTES = 16 << 20
MAX_ANSWER_ROWS = 100_000


class AnswerTooLargeError(Exception):
    """The database's answer is past a limit; the message says which."""


class PostgresRows:
    """Counts the rows in PostgreSQL's messages as their bytes pass: each message
    is a kind (`D` for a row), its length, and that many bytes less four."""

    def __init__(self) -> None:
        self._head = b""
        self._left = 0

    def __call__(self, data: bytes) -> int:
        """The rows that begin in `data`, the next bytes of the stream."""
        rows = 0
        at = 0
        while at < len(data):
            if self._left:
                passed = min(self._left, len(data) - at)
                self._left -= passed
                at += passed
                continue
            taken = data[at : at + 5 - len(self._head)]
            self._head += taken
            at += len(taken)
            if len(self._head) == 5:
                kind, size = struct.unpack("!cI", self._head)
                rows += kind == b"D"
                self._left = max(size - 4, 0)
                self._head = b""
        return rows


class LimitedAnswer(asyncio.Protocol):
    """Stands between a connection and its driver, and passes on what arrives until
    a limit is met. `rows_in` counts the rows in it, for a driver that hands over
    none before it has them all; any other caller counts its own (`count_rows`)."""

    def __init__(
        self,
        transport: asyncio.Transport,
        rows_in: Callable[[bytes], int] | None = None,
    ) -> None:
        self.exceeded: str | None = None
        self._transport = transport
        self._rows_in = rows_in
        self._bytes = 0
        self._rows = 0
        driver = transport.get_protocol()
        if not isinstance(driver, asyncio.Protocol):
            raise TypeError("The connection's driver reads no stream")
        self._driver = driver
        transport.set_protocol(self)

    def _refuse(self, limit: str) -> None:
        self.exceeded = f"The database's answer is larger than {limit}"
        self._transport.abort()

    def count_rows(self, rows: int) -> None:
        """Count `rows` more, and drop the connection past the limit."""
        self._rows += rows
        if self._rows > MAX_ANSWER_ROWS and self.exceeded is None:
            self._refuse(f"{MAX_ANSWER_ROWS} rows")

    def data_received(self, data: bytes) -> None:
        self._bytes += len(data)
        if self._bytes > MAX_ANSWER_BYTES and self.exceeded is None:
            self._refuse(f"{MAX_ANSWER_BYTES >> 20} MiB")
        elif self._rows_in is not None:
            self.count_rows(self._rows_in(data))
        if self.exceeded is None:
            self._driver.data_received(data)

    def eof_received(self) -> bool | None:
        return self._driver.eof_received()

    def connection_lost(self, exc: Exception | None) -> None:
        self._driver.connection_lost(exc)

    def pause_writing(self) -> None:
        self._driver.pause_writing()

    def resume_writing(self) -> None:
        self._driver.resume_writing()


@contextmanager
def limited_answer(
    transport: asyncio.Transport, rows_in: Callable[[bytes], int] | None = None
) -> Iterator[LimitedAnswer]:
    """Hold what the connection's driver is answered from here on to the limits.

    Raises:
        AnswerTooLargeError: Past one; the driver itself only sees its connection
            dropped, and whatever it raised of that is the cause.
    """
    limited = LimitedAnswer(transport, rows_in)
    try:
        yield limited
    except Exception as e:
        if limited.exceeded is not None:
            raise AnswerTooLargeError(limited.exceeded) from e
        raise
    if limited.exceeded is not None:
        # The driver had already received the end of the answer.
        raise AnswerTooLargeError(limited.exceeded)
