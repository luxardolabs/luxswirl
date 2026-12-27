"""Whether a PNG is one an AI assistant can be shown.

A model refuses a conversation that holds an image it cannot take, and that image
then stays in the conversation, so one that would be refused is never sent.
"""

import struct
import zlib
from collections.abc import Iterator

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_LENGTH_AND_NAME = struct.Struct(">I4s")
_CHECKSUM = struct.Struct(">I")
# Width, height, bits a sample and the kind of colour, then three bytes more.
_HEADER = struct.Struct(">IIBB3x")
# How many samples a pixel of each kind of colour takes.
_SAMPLES = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}

# The largest image sent, as the file is: as base64 it is a third larger, and 5 MB is
# the most a model takes.
MAX_IMAGE_BYTES = 3_750_000
# The longest side a model takes, in pixels: a long page's screenshot passes it.
MAX_IMAGE_SIDE = 8000
# How much of the picture is unpacked at once to see that it is all there.
_UNPACKED_AT_ONCE = 1024 * 1024

_NOT_WHOLE = "The file is not a whole PNG image"


def _chunks(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    """Each chunk's name and body, to the end of the file.

    Raises:
        ValueError: One is cut short, or its checksum is not its own.
    """
    at = len(_SIGNATURE)
    while at < len(data):
        if at + _LENGTH_AND_NAME.size > len(data):
            raise ValueError(_NOT_WHOLE)
        length, name = _LENGTH_AND_NAME.unpack_from(data, at)
        body_at = at + _LENGTH_AND_NAME.size
        end = body_at + length
        if end + _CHECKSUM.size > len(data):
            raise ValueError(_NOT_WHOLE)
        (checksum,) = _CHECKSUM.unpack_from(data, end)
        if zlib.crc32(memoryview(data)[at + 4 : end]) != checksum:
            raise ValueError(_NOT_WHOLE)
        yield name, data[body_at:end]
        at = end + _CHECKSUM.size


def _unpacks(packed: bytes, most: int) -> bool:
    """Whether the picture's data unpacks to its end, to no more than `most` bytes."""
    stream = zlib.decompressobj()
    size = 0
    while not stream.eof:
        try:
            piece = stream.decompress(packed, _UNPACKED_AT_ONCE)
        except zlib.error:
            return False
        packed = stream.unconsumed_tail
        size += len(piece)
        if size > most or (not piece and not packed and not stream.eof):
            return False
    return size > 0


def unfit_for_an_assistant(data: bytes) -> str | None:
    """Why `data` cannot be shown to an assistant as a PNG; None when it can. It
    unpacks the whole picture, so it belongs off the event loop."""
    if len(data) > MAX_IMAGE_BYTES:
        return (
            f"The image is {len(data) / 1_000_000:.1f} MB; "
            f"at most {MAX_IMAGE_BYTES / 1_000_000} MB can be shown"
        )
    if not data.startswith(_SIGNATURE):
        return _NOT_WHOLE
    try:
        chunks = list(_chunks(data))
    except ValueError:
        return _NOT_WHOLE
    # The file opens with its header and closes with its end mark.
    if len(chunks) < 3 or chunks[0][0] != b"IHDR" or chunks[-1][0] != b"IEND":
        return _NOT_WHOLE
    header = chunks[0][1]
    if len(header) != _HEADER.size:
        return _NOT_WHOLE
    width, height, bits, colour = _HEADER.unpack(header)
    if (
        not width
        or not height
        or colour not in _SAMPLES
        or bits not in (1, 2, 4, 8, 16)
    ):
        return _NOT_WHOLE
    if max(width, height) > MAX_IMAGE_SIDE:
        return (
            f"The image is {width} by {height} pixels; "
            f"at most {MAX_IMAGE_SIDE} a side can be shown"
        )
    # Each line and its filter; one sent in seven passes has some lines more.
    line = (width * _SAMPLES[colour] * bits + 7) // 8 + 1
    packed = b"".join(body for name, body in chunks if name == b"IDAT")
    return None if _unpacks(packed, 2 * line * height + 64) else _NOT_WHOLE
