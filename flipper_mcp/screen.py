"""Read the Flipper's screen through its RPC protocol.

The CLI command ``start_rpc_session`` switches the USB serial link to the
protobuf RPC protocol that qFlipper uses. One ``gui_start_screen_stream``
request makes the Flipper send ``gui_screen_frame`` messages; the first one is
enough. ``stop_session`` hands the link back to the CLI.

Only five fields of ``PB.Main`` are used, so they are encoded and decoded by
hand instead of adding a protobuf dependency. Field numbers come from
flipperdevices/flipperzero-protobuf (flipper.proto, gui.proto).
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Iterator

WIDTH = 128
HEIGHT = 64
FRAME_BYTES = WIDTH * HEIGHT // 8

# PB.Main field numbers.
_COMMAND_ID = 1
_STOP_SESSION = 19
_GUI_START_SCREEN_STREAM = 20
_GUI_STOP_SCREEN_STREAM = 21
_GUI_SCREEN_FRAME = 22
# PB_Gui.ScreenFrame field numbers.
_FRAME_DATA = 1


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Return (value, next position); raise IndexError when buf ends mid-varint."""
    shift = result = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _fields(msg: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    """Yield (field number, wire type, value) for one protobuf message."""
    pos = 0
    while pos < len(msg):
        key, pos = _read_varint(msg, pos)
        number, wire = key >> 3, key & 7
        value: int | bytes
        if wire == 0:
            value, pos = _read_varint(msg, pos)
        elif wire == 2:
            length, pos = _read_varint(msg, pos)
            value, pos = msg[pos : pos + length], pos + length
        elif wire == 5:
            value, pos = msg[pos : pos + 4], pos + 4
        elif wire == 1:
            value, pos = msg[pos : pos + 8], pos + 8
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire}.")
        yield number, wire, value


def _request(command_id: int, field: int) -> bytes:
    """A length-delimited PB.Main carrying one empty sub-message."""
    body = _varint(_COMMAND_ID << 3) + _varint(command_id) + _varint((field << 3) | 2) + b"\x00"
    return _varint(len(body)) + body


def start_stream_request(command_id: int = 1) -> bytes:
    return _request(command_id, _GUI_START_SCREEN_STREAM)


def stop_stream_request(command_id: int = 2) -> bytes:
    return _request(command_id, _GUI_STOP_SCREEN_STREAM)


def stop_session_request(command_id: int = 3) -> bytes:
    return _request(command_id, _STOP_SESSION)


def first_frame(buf: bytes) -> bytes | None:
    """Return the first complete screen frame in an RPC byte stream, if any."""
    pos = 0
    while pos < len(buf):
        try:
            length, start = _read_varint(buf, pos)
        except IndexError:
            return None
        end = start + length
        if end > len(buf):
            return None
        for number, wire, value in _fields(buf[start:end]):
            if number == _GUI_SCREEN_FRAME and wire == 2 and isinstance(value, bytes):
                for sub_number, sub_wire, data in _fields(value):
                    if (
                        sub_number == _FRAME_DATA
                        and sub_wire == 2
                        and isinstance(data, bytes)
                        and len(data) >= FRAME_BYTES
                    ):
                        return data[:FRAME_BYTES]
        pos = end
    return None


def _pixel(frame: bytes, x: int, y: int) -> bool:
    # Pages of 8 rows; bit 0 of each byte is the top row of its page.
    return bool(frame[x + (y // 8) * WIDTH] >> (y % 8) & 1)


def frame_to_png(frame: bytes, scale: int = 4) -> bytes:
    """Render a frame as a PNG: black pixels on the Flipper's orange backlight."""
    if not 1 <= scale <= 16:
        raise ValueError("scale must be between 1 and 16.")
    on, off = b"\x00\x00\x00", b"\xff\x8c\x00"
    rows = bytearray()
    for y in range(HEIGHT):
        row = b"".join((on if _pixel(frame, x, y) else off) * scale for x in range(WIDTH))
        rows += (b"\x00" + row) * scale

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", WIDTH * scale, HEIGHT * scale, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + chunk(b"IEND", b"")
    )


def frame_to_text(frame: bytes) -> str:
    """Render a frame with block characters, two pixel rows per line."""
    lines = []
    for y in range(0, HEIGHT, 2):
        line = []
        for x in range(WIDTH):
            top, bottom = _pixel(frame, x, y), _pixel(frame, x, y + 1)
            line.append("█" if top and bottom else "▀" if top else "▄" if bottom else " ")
        lines.append("".join(line).rstrip())
    return "\n".join(lines)
