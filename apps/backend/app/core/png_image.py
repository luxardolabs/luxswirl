"""Whether a PNG is one an AI assistant can be shown.

A model refuses a conversation that holds an image it cannot take, and that image
then stays in the conversation, so one that would be refused is never sent.
"""

import struct

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# The first chunk's length and name, then the image's width and height.
_HEADER = struct.Struct(">I4sII")

# The largest image sent, as the file is: as base64 it is a third larger, and 5 MB is
# the most a model takes.
MAX_IMAGE_BYTES = 3_750_000
# The longest side a model takes, in pixels: a long page's screenshot passes it.
MAX_IMAGE_SIDE = 8000


def unfit_for_an_assistant(data: bytes) -> str | None:
    """Why `data` cannot be shown to an assistant as a PNG; None when it can."""
    if len(data) > MAX_IMAGE_BYTES:
        return (
            f"The image is {len(data) / 1_000_000:.1f} MB; "
            f"at most {MAX_IMAGE_BYTES / 1_000_000} MB can be shown"
        )
    header = data[len(_SIGNATURE) : len(_SIGNATURE) + _HEADER.size]
    if not data.startswith(_SIGNATURE) or len(header) < _HEADER.size:
        return "The file is not a whole PNG image"
    _, name, width, height = _HEADER.unpack(header)
    if name != b"IHDR" or not width or not height:
        return "The file is not a whole PNG image"
    if max(width, height) > MAX_IMAGE_SIDE:
        return (
            f"The image is {width} by {height} pixels; "
            f"at most {MAX_IMAGE_SIDE} a side can be shown"
        )
    return None
