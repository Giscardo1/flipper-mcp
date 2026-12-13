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
from collections.abc import Callable, Iterator
from typing import NamedTuple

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
_FRAME_ORIENTATION = 2

# PB_Gui.ScreenOrientation. Apps drawn sideways (e.g. Tetris) still send a
# 128x64 buffer; the orientation says how to turn it upright, as qFlipper does.
HORIZONTAL, HORIZONTAL_FLIP, VERTICAL, VERTICAL_FLIP = 0, 1, 2, 3


class Frame(NamedTuple):
    data: bytes
    orientation: int = HORIZONTAL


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


def first_frame(buf: bytes) -> Frame | None:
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
                data, orientation = None, HORIZONTAL
                for sub_number, sub_wire, sub_value in _fields(value):
                    if sub_number == _FRAME_DATA and sub_wire == 2 and isinstance(sub_value, bytes):
                        data = sub_value
                    elif sub_number == _FRAME_ORIENTATION and isinstance(sub_value, int):
                        orientation = sub_value
                if data is not None and len(data) >= FRAME_BYTES:
                    return Frame(data[:FRAME_BYTES], orientation)
        pos = end
    return None


def _pixel(data: bytes, x: int, y: int) -> bool:
    # Pages of 8 rows; bit 0 of each byte is the top row of its page.
    return bool(data[x + (y // 8) * WIDTH] >> (y % 8) & 1)


def upright(frame: Frame) -> tuple[int, int, Callable[[int, int], bool]]:
    """Width, height and a pixel lookup for the frame turned the way it is read."""
    data, o = frame.data, frame.orientation
    if o == VERTICAL:  # rotate 90 degrees clockwise
        return HEIGHT, WIDTH, lambda x, y: _pixel(data, y, HEIGHT - 1 - x)
    if o == VERTICAL_FLIP:  # rotate 90 degrees counter-clockwise
        return HEIGHT, WIDTH, lambda x, y: _pixel(data, WIDTH - 1 - y, x)
    if o == HORIZONTAL_FLIP:  # rotate 180 degrees
        return WIDTH, HEIGHT, lambda x, y: _pixel(data, WIDTH - 1 - x, HEIGHT - 1 - y)
    return WIDTH, HEIGHT, lambda x, y: _pixel(data, x, y)


def frame_to_png(frame: Frame, scale: int = 4) -> bytes:
    """Render a frame as a PNG: black pixels on the Flipper's orange backlight."""
    if not 1 <= scale <= 16:
        raise ValueError("scale must be between 1 and 16.")
    width, height, pixel = upright(frame)
    on, off = b"\x00\x00\x00", b"\xff\x8c\x00"
    rows = bytearray()
    for y in range(height):
        row = b"".join((on if pixel(x, y) else off) * scale for x in range(width))
        rows += (b"\x00" + row) * scale

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width * scale, height * scale, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + chunk(b"IEND", b"")
    )


def frame_to_text(frame: Frame) -> str:
    """Render a frame with block characters, two pixel rows per line."""
    width, height, pixel = upright(frame)
    lines = []
    for y in range(0, height, 2):
        line = []
        for x in range(width):
            top, bottom = pixel(x, y), pixel(x, y + 1)
            line.append("█" if top and bottom else "▀" if top else "▄" if bottom else " ")
        lines.append("".join(line).rstrip())
    return "\n".join(lines)
