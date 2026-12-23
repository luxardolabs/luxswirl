"""How long a TCP connection took to open, as the kernel measured it.

An event loop learns that a connection opened only when it comes round to it.
With many checks started at the same moment that is tens of milliseconds later,
for a handshake of a fraction of one, so a clock read before and after the await
measures the agent's own load. Linux times the handshake itself (SYN sent to
SYN-ACK received) and keeps it on the socket.
"""

import asyncio
import socket
import struct

# `struct tcp_info` (linux/tcp.h), up to `tcpi_total_retrans`: eight bytes, then
# 32-bit fields.
_TCP_INFO_BYTES = 104
_RTT_OFFSET = 68
_TOTAL_RETRANS_OFFSET = 100


def handshake_ms(writer: asyncio.StreamWriter) -> float | None:
    """The milliseconds `writer`'s connection took to open. Read it before
    anything is sent: the kernel's figure then moves with the traffic.

    None when the kernel does not say (not Linux), or when the SYN was sent
    again: the figure is then the last try's alone, and the wait was a second or
    more, which a clock around the await measures well.
    """
    option = getattr(socket, "TCP_INFO", None)
    sock = writer.get_extra_info("socket")
    if option is None or sock is None:
        return None
    try:
        info = sock.getsockopt(socket.IPPROTO_TCP, option, _TCP_INFO_BYTES)
        rtt_us: int = struct.unpack_from("=I", info, _RTT_OFFSET)[0]
        resent: int = struct.unpack_from("=I", info, _TOTAL_RETRANS_OFFSET)[0]
    # swallowed-exceptions: a kernel without the option, or with a shorter answer,
    # leaves the caller its own clock.
    except OSError, struct.error:
        return None
    if resent or not rtt_us:
        return None
    return round(rtt_us / 1000, 2)
