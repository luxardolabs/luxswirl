"""SSRF-guarded httpx send and transport, shared by the http and json checks.

The connections are `shared.ssrf_http`'s, on the address the check's SSRF policy
allows. A pooled connection is reused only under the policy it was vetted under:
`VettedTransport` starts a new pool when the policy changes.

httpx's own ``follow_redirects`` never re-checks a hop, so redirects are followed
here, one request at a time: each hop to a new host opens a new connection, and
that connection is vetted like the first.

An answer is read here too, unpacked in bounded steps and never past
`MAX_BODY_BYTES`: httpx's own unpacking gives whatever a chunk expands to at
once, so a target could fill the agent's memory with a small gzip answer.
"""

import zlib
from collections.abc import Iterator
from typing import Any

import httpcore
import httpx

from app.checks._ssrf_policy import (
    allowed_addresses,
    block_private_networks,
    lookup_allowed_addresses,
)
from app.shared import ssrf_http

# The most of an answer a check reads, counted as unpacked. Far past what an
# API's status answer holds, and small enough for many checks at once.
MAX_BODY_BYTES = 32 << 20
# The most one unpacking step gives.
_STEP_BYTES = 64 * 1024
# The most codings one answer may be packed in; servers use one.
_MAX_CODINGS = 4


class ResponseTooLargeError(httpx.RequestError):
    """The answer holds more than `MAX_BODY_BYTES`."""

    def __init__(self, request: httpx.Request) -> None:
        super().__init__(
            f"The response is larger than {MAX_BODY_BYTES >> 20} MiB", request=request
        )


class Inflater:
    """Unpacks one `gzip` or `deflate` coding, at most `_STEP_BYTES` at a time."""

    def __init__(self, coding: str) -> None:
        self._gzip = coding == "gzip"
        self._stream = zlib.decompressobj(
            zlib.MAX_WBITS | 16 if self._gzip else zlib.MAX_WBITS
        )
        self._started = False

    def feed(self, data: bytes) -> Iterator[bytes]:
        """What `data` unpacks to, piece by piece.

        Raises:
            zlib.error: It is not that coding.
        """
        try:
            piece = self._stream.decompress(data, _STEP_BYTES)
        except zlib.error:
            # `deflate` is sent with or without its zlib header, as httpx reads it.
            if self._gzip or self._started:
                raise
            self._stream = zlib.decompressobj(-zlib.MAX_WBITS)
            piece = self._stream.decompress(data, _STEP_BYTES)
        self._started = True
        while piece:
            yield piece
            if self._stream.eof:
                return
            piece = self._stream.decompress(self._stream.unconsumed_tail, _STEP_BYTES)


def _unpacked(layers: list[Inflater], data: bytes) -> Iterator[bytes]:
    """`data` through every layer, outermost first."""
    if not layers:
        yield data
        return
    for piece in layers[0].feed(data):
        yield from _unpacked(layers[1:], piece)


def _layers(response: httpx.Response) -> list[Inflater]:
    """What unpacks the answer: its codings in the reverse of the order they
    were applied. One the agent never asks for is left as it came, as httpx
    leaves it.

    Raises:
        httpx.DecodingError: It is packed more times than any server packs.
    """
    said = response.headers.get_list("content-encoding", split_commas=True)
    codings = [coding.strip().lower() for coding in said]
    packed = [coding for coding in codings if coding in ("gzip", "deflate")]
    if len(packed) > _MAX_CODINGS:
        raise httpx.DecodingError(
            f"The response is packed {len(packed)} times", request=response.request
        )
    return [Inflater(coding) for coding in reversed(packed)]


async def _read(response: httpx.Response) -> httpx.Response:
    """The streamed `response` with its body read and unpacked.

    Raises:
        ResponseTooLargeError: It holds more than `MAX_BODY_BYTES`.
        httpx.DecodingError: It does not unpack.
    """
    layers = _layers(response)
    body = bytearray()
    try:
        async for data in response.aiter_raw():
            for piece in _unpacked(layers, data):
                body += piece
                if len(body) > MAX_BODY_BYTES:
                    raise ResponseTooLargeError(response.request)
    except zlib.error as e:
        raise httpx.DecodingError(
            f"The response does not unpack: {e}", request=response.request
        ) from e
    read = httpx.Response(
        response.status_code,
        content=bytes(body),
        request=response.request,
        extensions=response.extensions,
    )
    # As the target sent them: given to the constructor, `Content-Encoding`
    # would unpack the body a second time.
    read.headers = response.headers
    read.next_request = response.next_request
    return read


async def _send(client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
    """One request's answer, read within the limit and its connection released."""
    response = await client.send(request, follow_redirects=False, stream=True)
    try:
        return await _read(response)
    finally:
        await response.aclose()


class VettedTransport(ssrf_http.VettedTransport):
    """The shared transport under the policy the server sets. A pooled connection
    was vetted under the policy of its pool: when the policy changes, the next
    request starts a new pool, and the old one (whose in-flight requests finish on
    it) is closed with the transport.
    """

    def __init__(self, *, verify: bool) -> None:
        self._retired: list[httpcore.AsyncConnectionPool] = []
        self._policy = block_private_networks()
        super().__init__(
            verify=verify, allowed=allowed_addresses, lookup=lookup_allowed_addresses
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        policy = block_private_networks()
        if policy != self._policy:
            self._retired.append(self._pool)
            self._pool = self._new_pool()
            self._policy = policy
        return await super().handle_async_request(request)

    async def aclose(self) -> None:
        for pool in self._retired:
            await pool.aclose()
        self._retired.clear()
        await super().aclose()


async def ssrf_guarded_send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, Any],
    body: Any = None,
    follow_redirects: bool,
    timeout: float,
    max_redirects: int = 20,
) -> httpx.Response:
    """Send ``method url`` through ``client`` (a `VettedTransport` client),
    following redirects one hop at a time. Raises ``shared.ssrf.SsrfBlockedError``
    if a hop's host has no allowed address (the http/json checks surface that as
    a failure), and ``ResponseTooLargeError`` for an answer past `MAX_BODY_BYTES`,
    a redirect's own included.

    ``timeout`` is per-REQUEST on purpose: ``client`` is shared across checks (pooled by
    TLS-verify setting), so a client-level timeout would apply one check's value to
    every other check using the same pool."""
    content = None if method.upper() in ("GET", "HEAD", "OPTIONS") else body
    request = client.build_request(
        method, url, headers=headers, content=content, timeout=timeout
    )
    limit = max_redirects if follow_redirects else 0
    for _ in range(limit):
        response = await _send(client, request)
        if not response.is_redirect or response.next_request is None:
            return response
        request = response.next_request
        request.extensions["timeout"] = httpx.Timeout(timeout).as_dict()
    # Redirects disabled or limit reached — issue the final hop.
    return await _send(client, request)
