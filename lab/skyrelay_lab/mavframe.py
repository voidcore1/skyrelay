"""Splits a datagram into its MAVLink frames, just enough to count them and read one."""
from collections.abc import Iterator

V1_START, V1_HEADER = 0xFE, 6
V2_START, V2_HEADER = 0xFD, 10
CHECKSUM = 2
SIGNED_FLAG, SIGNATURE = 0x01, 13


def frames(datagram: bytes) -> Iterator[tuple[int, bytes]]:
    """Yields (msgid, payload) of each whole MAVLink 1 or 2 frame, and stops at anything else.

    Payloads come as they were sent: MAVLink 2 leaves out the zero bytes at their end.
    Checksums are not checked, because that takes a number per message from MAVLink's own
    definitions. So a damaged frame is yielded too, as long as its length fits.
    """
    start = 0
    while start < len(datagram):
        if datagram[start] == V1_START:
            header = datagram[start : start + V1_HEADER]
            if len(header) < V1_HEADER:
                return
            msgid = header[5]
            trailer = CHECKSUM
        elif datagram[start] == V2_START:
            header = datagram[start : start + V2_HEADER]
            if len(header) < V2_HEADER:
                return
            msgid = int.from_bytes(header[7:10], "little")
            trailer = CHECKSUM + (SIGNATURE if header[2] & SIGNED_FLAG else 0)
        else:
            return
        payload_start = start + len(header)
        payload_end = payload_start + header[1]
        end = payload_end + trailer
        if end > len(datagram):
            return
        yield msgid, datagram[payload_start:payload_end]
        start = end
