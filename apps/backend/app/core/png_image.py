"""Whether a PNG is one an AI assistant can be shown.

A model refuses a conversation that holds an image it cannot take, and that image
then stays in the conversation, so one that would be refused is never sent. Only the
form a browser writes its screenshots in is taken: eight bits a sample, red, green
and blue, with or without transparency, line by line. Any other PNG is read as unfit,
and is given as an address instead.
"""

import struct
import zlib
from collections.abc import Iterator

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_LENGTH_AND_NAME = struct.Struct(">I4s")
_CHECKSUM = struct.Struct(">I")
# Width, height, bits a sample, kind of colour, and how it is packed, filtered and
# interlaced.
_HEADER = struct.Struct(">IIBBBBB")
# How many bytes a pixel of each kind of colour takes: opaque, and with transparency.
_PIXEL = {2: 3, 6: 4}
# The filters a line may name.
_FILTERS = frozenset(range(5))

# The largest image sent, as the file is: as base64 it is a third larger, and 5 MB is
# the most a model takes.
MAX_IMAGE_BYTES = 3_750_000
# The longest side a model takes, in pixels: a long page's screenshot passes it.
MAX_IMAGE_SIDE = 8000
# The largest picture unpacked to see that it is all there: 1920 by 8000 pixels.
MAX_PICTURE_BYTES = 64_000_000
# A screenshot has some hundreds of chunks at most.
_MAX_CHUNKS = 10_000
_UNPACKED_AT_ONCE = 1024 * 1024

_NOT_WHOLE = "The file is not a whole PNG image as a browser writes one"


def _chunks(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    """Each chunk's name and body, to the end of the file.

    Raises:
        ValueError: One is cut short, its checksum is not its own, or there are too
            many.
    """
    at = len(_SIGNATURE)
    for _ in range(_MAX_CHUNKS):
        if at == len(data):
            return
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
    raise ValueError(_NOT_WHOLE)


def _is_whole_picture(packed: bytes, line: int, lines: int) -> bool:
    """Whether the data unpacks to exactly `lines` lines of `line` bytes, each naming a
    filter there is."""
    stream = zlib.decompressobj()
    size = 0
    while not stream.eof:
        try:
            piece = stream.decompress(packed, _UNPACKED_AT_ONCE)
        except zlib.error:
            return False
        packed = stream.unconsumed_tail
        if not piece and not packed and not stream.eof:
            return False
        first = -size % line
        if not _FILTERS.issuperset(piece[first::line]):
            return False
        size += len(piece)
        if size > line * lines:
            return False
    return size == line * lines and not stream.unused_data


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
    # The file opens with its header and closes with its end mark. A name in capitals
    # is of a chunk a reader must know: between the two, only the picture is, in chunks
    # that follow one another.
    names = [name for name, _ in chunks]
    picture = [at for at, name in enumerate(names) if name == b"IDAT"]
    if (
        len(names) < 3
        or (names[0], names[-1]) != (b"IHDR", b"IEND")
        or any(name[:1].isupper() and name != b"IDAT" for name in names[1:-1])
        or not picture
        or picture[-1] - picture[0] >= len(picture)
        or len(chunks[0][1]) != _HEADER.size
        or chunks[-1][1]
    ):
        return _NOT_WHOLE
    width, height, bits, colour, *packing = _HEADER.unpack(chunks[0][1])
    if not width or not height or bits != 8 or colour not in _PIXEL or any(packing):
        return _NOT_WHOLE
    if max(width, height) > MAX_IMAGE_SIDE:
        return (
            f"The image is {width} by {height} pixels; "
            f"at most {MAX_IMAGE_SIDE} a side can be shown"
        )
    # Each line is led by the filter it was written with.
    line = 1 + width * _PIXEL[colour]
    if line * height > MAX_PICTURE_BYTES:
        return f"The image is {width} by {height} pixels, too many to be shown"
    packed = b"".join(body for name, body in chunks if name == b"IDAT")
    return None if _is_whole_picture(packed, line, height) else _NOT_WHOLE
