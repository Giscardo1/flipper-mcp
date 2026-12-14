from __future__ import annotations

import struct
import zlib

import pytest

from flipper_mcp import screen
from flipper_mcp.bridge import FlipperError
from tests.test_bridge import connected_bridge  # noqa: F401  (pytest fixture)


def _frame_with_pixels(*pixels: tuple[int, int]) -> bytes:
    frame = bytearray(screen.FRAME_BYTES)
    for x, y in pixels:
        frame[x + (y // 8) * screen.WIDTH] |= 1 << (y % 8)
    return bytes(frame)


def _frame_message(frame: bytes, command_id: int = 1, orientation: int = 0) -> bytes:
    inner = b"\x0a" + screen._varint(len(frame)) + frame
    if orientation:
        inner += b"\x10" + screen._varint(orientation)
    body = b"\x08" + screen._varint(command_id) + b"\xb2\x01" + screen._varint(len(inner)) + inner
    return screen._varint(len(body)) + body


def test_requests_match_the_protobuf_encoding():
    # PB.Main{command_id: 1, gui_start_screen_stream_request: {}}
    assert screen.start_stream_request(1) == b"\x05\x08\x01\xa2\x01\x00"
    assert screen.stop_stream_request(2) == b"\x05\x08\x02\xaa\x01\x00"
    assert screen.stop_session_request(3) == b"\x05\x08\x03\x9a\x01\x00"


def test_first_frame_waits_for_a_complete_message():
    frame = _frame_with_pixels((0, 0))
    message = _frame_message(frame)
    assert screen.first_frame(message[:-10]) is None
    assert screen.first_frame(message) == screen.Frame(frame, screen.HORIZONTAL)


def test_first_frame_skips_other_messages():
    frame = _frame_with_pixels((5, 9))
    empty_reply = b"\x04\x08\x01\x10\x00"  # command_id 1, command_status OK
    parsed = screen.first_frame(empty_reply + _frame_message(frame))
    assert parsed is not None
    assert parsed.data == frame


def test_first_frame_reads_the_orientation():
    frame = _frame_with_pixels((0, 0))
    parsed = screen.first_frame(_frame_message(frame, orientation=screen.VERTICAL))
    assert parsed == screen.Frame(frame, screen.VERTICAL)


@pytest.mark.parametrize(
    ("orientation", "size", "lit"),
    [
        # Raw pixel (0, 0) is the top-left corner of the 128x64 buffer.
        (screen.HORIZONTAL, (128, 64), (0, 0)),
        (screen.HORIZONTAL_FLIP, (128, 64), (127, 63)),
        (screen.VERTICAL, (64, 128), (63, 0)),
        (screen.VERTICAL_FLIP, (64, 128), (0, 127)),
    ],
)
def test_upright_turns_sideways_frames(orientation, size, lit):
    width, height, pixel = screen.upright(screen.Frame(_frame_with_pixels((0, 0)), orientation))
    assert (width, height) == size
    on = [(x, y) for y in range(height) for x in range(width) if pixel(x, y)]
    assert on == [lit]


def test_text_rendering_uses_half_blocks():
    frame = _frame_with_pixels((0, 0), (1, 1), (2, 0), (2, 1))
    first_line = screen.frame_to_text(screen.Frame(frame)).splitlines()[0]
    assert first_line == "▀▄█"


def test_png_is_valid_and_scaled():
    png = screen.frame_to_png(screen.Frame(_frame_with_pixels((0, 0))), scale=2)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", png[16:24])
    assert (width, height) == (256, 128)
    idat_len = struct.unpack(">I", png[33:37])[0]
    raw = zlib.decompress(png[41 : 41 + idat_len])
    assert raw[:7] == bytes(7)  # filter byte + two black pixels at scale 2


def test_png_rejects_bad_scale():
    with pytest.raises(ValueError):
        screen.frame_to_png(screen.Frame(bytes(screen.FRAME_BYTES)), scale=0)


def test_vertical_png_is_portrait():
    png = screen.frame_to_png(screen.Frame(bytes(screen.FRAME_BYTES), screen.VERTICAL), scale=1)
    assert struct.unpack(">II", png[16:24]) == (64, 128)


def test_capture_screen_returns_frame_and_restores_cli(connected_bridge):  # noqa: F811
    bridge, port = connected_bridge
    frame = _frame_with_pixels((10, 10))

    def respond(payload):
        if payload == screen.start_stream_request():
            port.incoming.put(_frame_message(frame))
        elif payload == b"\r\n":
            port.incoming.put(b"\r\n>: ")

    port.on_write = respond
    assert bridge.capture_screen(timeout=1.0) == screen.Frame(frame)
    sent = b"".join(port.writes)
    assert b"start_rpc_session\r" in sent
    assert screen.stop_stream_request() + screen.stop_session_request() in sent
    assert bridge.alive


def test_capture_screen_times_out_with_actionable_error(connected_bridge):  # noqa: F811
    bridge, port = connected_bridge
    with pytest.raises(FlipperError, match="No screen frame"):
        bridge.capture_screen(timeout=0.2)
    assert screen.stop_session_request() in b"".join(port.writes)
