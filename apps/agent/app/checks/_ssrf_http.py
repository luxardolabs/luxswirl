"""SSRF-guarded httpx send and transport, shared by the http and json checks.

The connections are `shared.ssrf_http`'s, on the address the check's SSRF policy
allows. A pooled connection is reused only under the policy it was vetted under:
`VettedTransport` starts a new pool when the policy changes.

httpx's own ``follow_redirects`` never re-checks a hop, so redirects are followed
here, one request at a time: each hop to a new host opens a new connection, and
that connection is vetted like the first.

An answer is read here too, unpacked in small steps that let the event loop's other
tasks run between them, and never past `MAX_BODY_BYTES` at any of its codings:
httpx's own unpacking gives whatever a chunk expands to at once, so a target could
fill the agent's memory, or stop the whole agent, with a small gzip answer.
"""

import asyncio
import time
import zlib
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

import httpcore
import httpx

from app.checks._charset import declared_charset, header_charset, reads_as_text
from app.checks._request import RequestSettings
from app.checks._ssrf_policy import (
    allowed_addresses,
    assert_ip_allowed,
    block_private_networks,
    lookup_allowed_addresses,
)
from app.core.telemetry import create_client_span
from app.shared import ssrf_http
from app.shared.secret_mask import SecretMask

# The most of an answer a check reads, counted as unpacked. Far past what an
# API's status answer holds, and small enough for many checks at once.
MAX_BODY_BYTES = 32 << 20
# The most one unpacking step gives.
_STEP_BYTES = 64 * 1024
# The first read of a gzip or deflate stream; the next ones double, to a step.
_FIRST_READ_BYTES = 256
_GZIP_MAGIC = b"\x1f\x8b"
# The most a coding is given to unpack: the limit, and room for what packing adds
# to an answer that does not shrink.
_MAX_PACKED_BYTES = MAX_BODY_BYTES + (1 << 20)
# How long one answer is unpacked before the event loop's other tasks get a turn.
_TURN_SECONDS = 0.005
# The most codings one answer may be packed in; servers use one.
_MAX_CODINGS = 4


class _PastLimitError(Exception):
    """More was read or unpacked than the limit allows."""


class ResponseTooLargeError(httpx.RequestError):
    """The answer holds more than `MAX_BODY_BYTES`."""

    def __init__(self, request: httpx.Request) -> None:
        super().__init__(
            f"The response is larger than {MAX_BODY_BYTES >> 20} MiB", request=request
        )


class Inflater:
    """Unpacks one `gzip` or `deflate` coding in small steps, reading nothing past
    its end: what follows a stream is dropped, unless it is a gzip member more (a
    gzip answer is one or several, end to end).
    """

    def __init__(self, coding: str) -> None:
        self._gzip = coding == "gzip"
        # None while a stream has not begun: its first two bytes are awaited.
        self._stream: zlib._Decompress | None = None
        self._first = True
        self._ended = False
        self._held = b""
        self._read_size = _FIRST_READ_BYTES

    def _begin(self) -> zlib._Decompress | None:
        """The stream whose first bytes are held, once there are two; None until
        then, and where no stream follows the last."""
        if not self._first:
            # Zeros may pad the end of a member.
            self._held = self._held.lstrip(b"\0")
        if len(self._held) < 2:
            return None
        if self._first and not self._gzip:
            # `deflate` is sent with or without its zlib header.
            head = int.from_bytes(self._held[:2])
            zlib_header = head >> 8 & 0x0F == zlib.DEFLATED and head % 31 == 0
            wbits = zlib.MAX_WBITS if zlib_header else -zlib.MAX_WBITS
        elif self._first or self._held.startswith(_GZIP_MAGIC):
            wbits = zlib.MAX_WBITS | 16
        else:
            self._ended = True
            self._held = b""
            return None
        self._first = False
        self._read_size = _FIRST_READ_BYTES
        return zlib.decompressobj(wbits)

    def feed(self, data: bytes) -> Iterator[bytes]:
        """What `data` unpacks to, a piece of at most `_STEP_BYTES` a step. A step
        that gives nothing yields b"", so its caller can stop between any two.

        Raises:
            zlib.error: It is not that coding.
        """
        at = 0
        while at < len(data) and not self._ended:
            # A stream is read in slices that grow with it: zlib copies what
            # follows its end, which many tiny members would make the whole cost.
            taken = data[at : at + self._read_size]
            at += len(taken)
            if self._stream is None:
                self._held += taken
                self._stream = self._begin()
                if self._stream is None:
                    yield b""
                    continue
                taken, self._held = self._held, b""
            yield from self._inflate(self._stream, taken)
            if self._stream.eof:
                at -= len(self._stream.unused_data)
                self._stream = None
                self._ended = not self._gzip
            else:
                self._read_size = min(self._read_size * 2, _STEP_BYTES)

    @staticmethod
    def _inflate(stream: zlib._Decompress, data: bytes) -> Iterator[bytes]:
        """`data` through one stream, up to the stream's end."""
        while True:
            piece = stream.decompress(data, _STEP_BYTES)
            yield piece
            data = stream.unconsumed_tail
            if stream.eof or (not data and len(piece) < _STEP_BYTES):
                return


class Unpacker:
    """An answer's codings, undone outermost first. What each gives is held to a
    limit of its own, so no answer makes the agent unpack without end, however
    little of it comes out last."""

    def __init__(self, layers: list[Inflater]) -> None:
        self._layers = layers
        self._given = [0] * (len(layers) + 1)

    def feed(self, data: bytes, layer: int = 0) -> Iterator[bytes]:
        """What `data` unpacks to, step by step (see `Inflater.feed`).

        Raises:
            _PastLimitError: The answer, or what one coding gave, is past the limit.
            zlib.error: It does not unpack.
        """
        self._given[layer] += len(data)
        last = layer == len(self._layers)
        if self._given[layer] > (MAX_BODY_BYTES if last else _MAX_PACKED_BYTES):
            raise _PastLimitError
        if last or not data:
            yield data
            return
        for piece in self._layers[layer].feed(data):
            yield from self.feed(piece, layer + 1)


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
    unpacker = Unpacker(_layers(response))
    body = bytearray()
    turn = time.monotonic() + _TURN_SECONDS
    try:
        async for data in response.aiter_raw():
            for piece in unpacker.feed(data):
                body += piece
                if time.monotonic() >= turn:
                    # Every other task gets its turn, the check's timeout too.
                    await asyncio.sleep(0)
                    turn = time.monotonic() + _TURN_SECONDS
    except _PastLimitError as e:
        raise ResponseTooLargeError(response.request) from e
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
    if read.charset_encoding and not reads_as_text(read.charset_encoding):
        read.encoding = "utf-8"
    return read


# Where a response keeps the certificate its connection was given (DER).
CERTIFICATE = "luxswirl_certificate"


async def _send(
    client: httpx.AsyncClient, request: httpx.Request, *, authorized: bool
) -> httpx.Response:
    """One request's answer, read within the limit and its connection released.
    `authorized`: it carries an `Authorization` of the check's own, which a user in its
    URL would replace."""
    with create_client_span("VettedTransport", "send"):
        response = await client.send(
            request,
            auth=httpx.Auth() if authorized else httpx.USE_CLIENT_DEFAULT,
            follow_redirects=False,
            stream=True,
        )
        try:
            stream = response.extensions.get("network_stream")
            tls = stream.get_extra_info("ssl_object") if stream is not None else None
            certificate = tls.getpeercert(binary_form=True) if tls is not None else None
            read = await _read(response)
            read.extensions[CERTIFICATE] = certificate
            return read
        finally:
            await response.aclose()


async def _masked(response: httpx.Response, mask: SecretMask) -> httpx.Response:
    """`response` without the secrets its request carried, before anything reads it: a
    page that repeats them would tell an assertion what they are."""
    body = response.content
    charset = header_charset(response) or declared_charset(body)
    for form, hidden in mask.byte_forms(charset):
        if form in body:
            body = body.replace(form, hidden)
        # A form is looked for through the whole answer: every other task gets its turn.
        await asyncio.sleep(0)
    masked = httpx.Response(
        response.status_code,
        content=body,
        request=response.request,
        extensions=response.extensions,
    )
    # Its length would tell how long the value is.
    masked.headers = httpx.Headers(
        [
            (mask.text(name), mask.text(value))
            for name, value in response.headers.multi_items()
            if name.lower() != "content-length"
        ],
        # As they were read: a name in a site's own letters is no ASCII.
        encoding=response.headers.encoding,
    )
    masked.next_request = response.next_request
    if masked.charset_encoding and not reads_as_text(masked.charset_encoding):
        masked.encoding = "utf-8"
    return masked


# Where the request being sent dials, by the host and port of its URL: a check's
# `connect_to`. Read as the connection opens, in the task that sends it.
_dialled: ContextVar[dict[tuple[str, int], tuple[str, int]] | None] = ContextVar(
    "dialled", default=None
)


def _dialled_for(host: str, port: int) -> tuple[str, int]:
    return (_dialled.get() or {}).get((host, port), (host, port))


class VettedTransport(ssrf_http.VettedTransport):
    """The shared transport under the policy the server sets. A pooled connection
    was vetted under the policy of its pool: when the policy changes, the next
    request starts a new pool, and the old one (whose in-flight requests finish on
    it) is closed with the transport.
    """

    def __init__(self, *, verify: bool, reuse: bool = True) -> None:
        self._retired: list[httpcore.AsyncConnectionPool] = []
        self._policy = block_private_networks()
        super().__init__(
            verify=verify,
            allowed=allowed_addresses,
            lookup=lookup_allowed_addresses,
            judge=assert_ip_allowed,
            # Only where no other request is handed the connection it opens.
            route=None if reuse else _dialled_for,
            keepalive=20 if reuse else 0,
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


def _where(url: httpx.URL, sending: RequestSettings) -> dict[Any, tuple[str, int]]:
    """Where a request for `url` dials, when that is not the address of its name."""
    if sending.connect_to is None:
        return {}
    port = url.port or (443 if url.scheme == "https" else 80)
    # The host as the client hands it to the connection.
    host = url.raw_host.decode("ascii")
    return {(host, port): (sending.connect_to.host, sending.connect_to.port)}


async def ssrf_guarded_send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    sending: RequestSettings,
    follow_redirects: bool,
    timeout: float,
    max_redirects: int = 20,
) -> httpx.Response:
    """Send ``method url`` with what `sending` holds, through ``client`` (the one
    `agent.http_client.client_for` gives for `sending`), following redirects one hop
    at a time. Raises ``shared.ssrf.SsrfBlockedError`` if a hop's host has no allowed
    address (the http/json checks surface that as a failure), and
    ``ResponseTooLargeError`` for an answer past `MAX_BODY_BYTES`, a redirect's own
    included.

    The check's headers go to its own address alone, and to the same host moved to
    https (`RequestSettings.goes_on_to`): a hop elsewhere goes without them, and one
    that would take a secret or a body there is refused (``RedirectRefusedError``).

    ``timeout`` is per-REQUEST on purpose: ``client`` is shared across checks (pooled by
    TLS-verify setting), so a client-level timeout would apply one check's value to
    every other check using the same pool.

    A cookie an answer sets is sent on this run's later hops alone, as a browser
    follows a sign-in's redirects; the client itself keeps none.

    The answer's ``extensions[CERTIFICATE]`` is what the first connection was given."""
    dialled = _dialled.set(_where(httpx.URL(url), sending))
    try:
        response = await _follow(
            client, method, url, sending, timeout, max_redirects * follow_redirects
        )
    finally:
        _dialled.reset(dialled)
    if sending.names:
        return await _masked(response, sending.secrets.mask)
    return response


def _cookies(own: str, given: str) -> str:
    """A check's own `Cookie` value, and after it those answers `given` since, which
    replace its own of the same name."""
    names = {each.partition("=")[0].strip() for each in given.split(";")}
    kept = [
        e.strip() for e in own.split(";") if e.partition("=")[0].strip() not in names
    ]
    return "; ".join([*filter(None, kept), *filter(None, [given])])


async def _follow(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    sending: RequestSettings,
    timeout: float,
    limit: int,
) -> httpx.Response:
    """The answer at the end of at most `limit` redirects."""
    cookies = httpx.Cookies()
    headers, body = sending.filled_for(httpx.URL(url))
    has_body = method.upper() not in ("GET", "HEAD", "OPTIONS")
    request = client.build_request(
        method,
        url,
        headers=headers,
        content=body if has_body else None,
        timeout=timeout,
    )
    first, carries = request.url, True
    own = {name.lower(): value for name, value in headers.items()}
    authorized = "authorization" in own
    response = await _send(client, request, authorized=authorized)
    certificate = response.extensions[CERTIFICATE]
    for _ in range(limit):
        if not response.is_redirect or response.next_request is None:
            break
        cookies.extract_cookies(response)
        request = response.next_request
        if carries and not sending.goes_on_to(
            first, request.url, has_body=request.method == method.upper()
        ):
            carries = False
        if not carries:
            for name in own:
                request.headers.pop(name, None)
                if name in client.headers:
                    request.headers[name] = client.headers[name]
        cookies.set_cookie_header(request)
        if carries and "cookie" in own:
            request.headers["cookie"] = _cookies(
                own["cookie"], request.headers.get("cookie", "")
            )
        request.extensions["timeout"] = httpx.Timeout(timeout).as_dict()
        response = await _send(client, request, authorized=carries and authorized)
    response.extensions[CERTIFICATE] = certificate
    return response
