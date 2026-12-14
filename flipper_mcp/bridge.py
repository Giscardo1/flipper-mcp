"""Serial bridge to a Flipper Zero over USB-CDC.

Design notes:
  - Flipper exposes a line-oriented CLI over /dev/cu.usbmodemflip_* on macOS
    and /dev/serial/by-id/*Flipper* on Linux. Default framing is just CRLF.
  - The CLI echoes input and paints ANSI colors/escape codes. Both are
    stripped before returning output to the caller.
  - One-shot commands finish only after a trailing prompt and a quiet period.
    Silence after an echo is not completion. Streaming commands are explicitly
    interrupted before waiting for the prompt.
  - A reader thread owns serial reads; a separate transaction lock prevents
    callers from consuming or clearing each other's responses.
  - ``interrupt()`` may run from another thread while a stream holds the
    transaction lock. It asks the stream to stop early, then sends its own
    Ctrl-C once the stream has released the link.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import os
import platform
import re
import sys
import threading
import time
from collections.abc import Callable, Generator

import serial

from . import screen

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b[=>]|\x1b\][^\x07]*\x07")
PROMPT = ">:"


class FlipperError(RuntimeError):
    pass


class FlipperBridge:
    """Thin wrapper around a Flipper Zero's USB-CDC CLI.

    Use ``send(cmd)`` for short one-shot commands that return a prompt.
    Use ``stream(cmd, duration)`` for commands that run continuously and
    need a Ctrl-C to stop (subghz rx, ir rx, nfc detect, etc).
    """

    def __init__(
        self,
        port: str | None = None,
        baudrate: int = 115200,
        read_timeout: float = 0.05,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        # Polled while a stream runs; True ends the stream early.
        self._cancelled = cancelled
        self.port = port or self._auto_detect()
        try:
            self._ser = serial.Serial(
                self.port,
                baudrate=baudrate,
                timeout=read_timeout,
                write_timeout=2.0,
            )
        except serial.SerialException as e:
            # Errno 16 (EBUSY) on macOS almost always means Chrome's Web Serial
            # API (lab.flipper.net) or qFlipper has the port open. Give the
            # caller an actionable fix, not a stack trace.
            if "Resource busy" in str(e) or "Errno 16" in str(e):
                raise FlipperError(
                    f"Flipper port {self.port} is busy — another app has it open. "
                    "Common culprits: the 'Flipper Lab' tab in Chrome "
                    "(lab.flipper.net), qFlipper, or an open `screen`/`tio` "
                    "session. Close it and retry."
                ) from e
            raise FlipperError(f"Could not open {self.port}: {e}") from e
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._transaction_lock = threading.Lock()
        self._stop = threading.Event()
        self._interrupt_requested = threading.Event()
        self._alive = threading.Event()
        self._alive.set()
        self._reader = threading.Thread(target=self._read_loop, name="flipper-reader", daemon=True)
        self._reader.start()
        try:
            self._handshake()
        except BaseException:
            self.close()
            raise

    # -- discovery ----------------------------------------------------------

    @staticmethod
    def _auto_detect() -> str:
        sysname = platform.system()
        if sysname == "Darwin":
            candidates = sorted(glob.glob("/dev/cu.usbmodemflip_*"))
        elif sysname == "Linux":
            candidates = sorted(glob.glob("/dev/serial/by-id/*Flipper*"))
        else:
            candidates = []
        if not candidates:
            raise FlipperError(
                f"No Flipper Zero detected on {sysname}. "
                "Plug in via USB-C, confirm the device is unlocked, "
                "or set FLIPPER_PORT to an explicit device path."
            )
        return candidates[0]

    # -- reader thread ------------------------------------------------------

    def _read_loop(self) -> None:
        try:
            while not self._stop.is_set():
                data = self._ser.read(4096)
                if data:
                    with self._lock:
                        self._buf.extend(data)
        except (serial.SerialException, OSError):
            # Port went away (unplug, reset). The next caller must reconnect.
            pass
        finally:
            self._alive.clear()

    @property
    def alive(self) -> bool:
        return self._alive.is_set()

    def _drain(self) -> None:
        with self._lock:
            self._buf.clear()

    def _snapshot(self) -> bytes:
        with self._lock:
            data = bytes(self._buf)
            self._buf.clear()
        return data

    def _peek_size(self) -> int:
        with self._lock:
            return len(self._buf)

    def _ends_with_prompt(self) -> bool:
        """True when the buffer tail is the CLI prompt, i.e. a command finished."""
        with self._lock:
            tail = bytes(self._buf[-64:])
        text = ANSI_RE.sub("", tail.decode("utf-8", errors="replace"))
        return re.search(r"(?:^|[\r\n])>:\s*$", text) is not None

    # -- writing ------------------------------------------------------------

    def _write(self, payload: str) -> None:
        self._write_bytes(payload.encode("utf-8"))

    def _write_bytes(self, payload: bytes) -> None:
        if not self.alive:
            raise FlipperError("The Flipper serial link is closed or disconnected.")
        try:
            self._ser.write(payload)
            self._ser.flush()
        except (serial.SerialException, OSError) as e:
            self._alive.clear()
            raise FlipperError(f"Lost the Flipper serial link: {e}") from e

    # -- waiting ------------------------------------------------------------

    def _wait_quiet(self, timeout: float, quiet_ms: int) -> None:
        """Wait for a quiet trailing prompt, never for silence alone."""
        quiet_s = quiet_ms / 1000.0
        deadline = time.monotonic() + timeout
        last_size = self._peek_size()
        last_change = time.monotonic()

        while True:
            if not self.alive:
                raise FlipperError("The Flipper serial link closed before the command completed.")
            now = time.monotonic()
            size = self._peek_size()
            if size != last_size:
                last_size = size
                last_change = now
            if self._ends_with_prompt() and now - last_change >= quiet_s:
                return
            if now >= deadline:
                raise FlipperError(
                    f"Timed out after {timeout:g}s waiting for the Flipper CLI prompt."
                )
            time.sleep(min(0.02, deadline - now))

    @contextlib.contextmanager
    def _transaction(self, timeout: float) -> Generator[None]:
        if not self._transaction_lock.acquire(timeout=max(0.0, timeout)):
            raise FlipperError("Timed out waiting for another Flipper operation to finish.")
        try:
            if not self.alive:
                raise FlipperError("The Flipper serial link is closed or disconnected.")
            try:
                yield
            except BaseException:
                # A partial response cannot safely frame the next command.
                self.close()
                raise
        finally:
            self._transaction_lock.release()

    # -- cleanup ------------------------------------------------------------

    @staticmethod
    def _clean(raw: bytes, cmd: str | None = None) -> str:
        text = raw.decode("utf-8", errors="replace")
        text = ANSI_RE.sub("", text)
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        # Strip a leading echo of the command we just sent.
        if cmd:
            stripped_cmd = cmd.strip()
            lines = text.split("\n", 1)
            if lines and lines[0].strip() == stripped_cmd:
                text = lines[1] if len(lines) > 1 else ""

        # Strip trailing prompt (">:" with optional whitespace).
        text = text.rstrip()
        while text.endswith(PROMPT):
            text = text[: -len(PROMPT)].rstrip()
        return text

    # -- lifecycle ----------------------------------------------------------

    def _handshake(self) -> None:
        # macOS opens USB-CDC with DTR asserted, which triggers the Flipper's
        # welcome banner (ASCII dolphin + firmware string + prompt). If we
        # drain too early the banner leaks into the first command's output.
        # Require a quiet prompt before draining the welcome banner.
        self._write("\r\n")
        self._wait_quiet(timeout=3.0, quiet_ms=500)
        self._drain()

    def close(self) -> None:
        self._alive.clear()
        self._stop.set()
        with contextlib.suppress(Exception):
            self._ser.close()
        if self._reader is not threading.current_thread():
            self._reader.join(timeout=1.0)

    # -- public API ---------------------------------------------------------

    @staticmethod
    def _check_text(text: str, allowed_controls: str = "") -> None:
        if any(
            (ord(char) < 32 or ord(char) == 127) and char not in allowed_controls for char in text
        ):
            raise FlipperError("CLI input contains unsupported control characters.")

    def send(self, cmd: str, timeout: float = 10.0, quiet_ms: int = 300) -> str:
        """Run a one-shot command; raise if no settled prompt arrives in time."""
        self._check_text(cmd)
        with self._transaction(timeout):
            self._drain()
            self._write(cmd + "\r\n")
            self._wait_quiet(timeout, quiet_ms)
            return self._clean(self._snapshot(), cmd)

    def stream(
        self,
        cmd: str,
        duration: float,
        post_timeout: float = 5.0,
        quiet_ms: int = 300,
    ) -> str:
        """Run a streaming command for up to `duration` seconds, Ctrl-C, return output.

        The stream ends early when the device returns to the prompt, when
        ``interrupt()`` runs on another thread, or when ``cancelled`` returns True.
        """
        self._check_text(cmd)
        with self._transaction(post_timeout):
            self._drain()
            try:
                self._write(cmd + "\r\n")
                deadline = time.monotonic() + duration
                while self.alive and not self._ends_with_prompt() and not self._stop_requested():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.02, remaining))
            finally:
                if self.alive and not self._ends_with_prompt():
                    self._write("\x03")  # Ctrl-C, even if the wait was interrupted
            self._wait_quiet(post_timeout, quiet_ms)
            return self._clean(self._snapshot(), cmd)

    def _stop_requested(self) -> bool:
        if self._interrupt_requested.is_set():
            return True
        return self._cancelled is not None and self._cancelled()

    def interrupt(self, timeout: float = 10.0) -> str:
        """Send a lone Ctrl-C to recover from a stuck streaming command.

        Useful when an earlier call left the Flipper in a listening state
        (e.g. ``subghz rx_raw`` invoked via ``flipper_cli`` without a
        terminating Ctrl-C). An active ``stream()`` on another thread stops
        early first, so this waits only for it to settle, not for its full
        duration. Returns whatever output the CLI emits while closing out.
        """
        self._interrupt_requested.set()
        try:
            with self._transaction(timeout):
                self._interrupt_requested.clear()
                self._drain()
                self._write("\x03")
                self._wait_quiet(timeout=2.0, quiet_ms=200)
                return self._clean(self._snapshot())
        finally:
            self._interrupt_requested.clear()

    def capture_screen(self, timeout: float = 5.0) -> screen.Frame:
        """Return one 128x64 screen frame (1024 bytes, 1 bit per pixel) and its orientation.

        Switches the link to the RPC protocol with ``start_rpc_session``, asks
        for a screen stream, keeps the first frame, then stops the stream and
        the session so the CLI prompt comes back for the next command.
        """
        with self._transaction(timeout):
            self._drain()
            self._write("start_rpc_session\r")
            time.sleep(0.3)  # let the CLI echo the command and switch modes
            self._drain()
            frame = None
            try:
                self._write_bytes(screen.start_stream_request())
                deadline = time.monotonic() + timeout
                while frame is None:
                    if not self.alive:
                        raise FlipperError(
                            "The Flipper serial link closed during the screen capture."
                        )
                    with self._lock:
                        data = bytes(self._buf)
                    frame = screen.first_frame(data)
                    if frame is None:
                        if time.monotonic() >= deadline:
                            raise FlipperError(
                                f"No screen frame arrived within {timeout:g}s. "
                                "Close qFlipper or lab.flipper.net and retry."
                            )
                        time.sleep(0.02)
            finally:
                if self.alive:
                    self._write_bytes(screen.stop_stream_request() + screen.stop_session_request())
            time.sleep(0.3)
            self._drain()
            self._write("\r\n")
            self._wait_quiet(timeout=3.0, quiet_ms=200)
            self._drain()
            return frame

    def write_file(
        self,
        path: str,
        content: str,
        end_timeout: float = 3.0,
    ) -> str:
        """Write text content to a file on the Flipper via the CLI.

        Uses ``storage write <path>`` which reads stdin until Ctrl-C. Small
        text files only — not suitable for binary payloads or large files.
        """
        self._check_text(path)
        self._check_text(content, allowed_controls="\t\r\n")
        with self._transaction(end_timeout):
            self._drain()
            try:
                # CR enters stdin mode; a trailing LF would become file data.
                self._write(f"storage write {path}\r")
                # Give the Flipper a moment to open the file and start reading.
                time.sleep(0.3)
                if self._ends_with_prompt():
                    raise FlipperError("Storage write exited before accepting content.")
                self._write(content)
            finally:
                if self.alive and not self._ends_with_prompt():
                    self._write("\x03")  # end write session, including on failure
            self._wait_quiet(timeout=end_timeout, quiet_ms=300)
            return self._clean(self._snapshot())


# ---------------------------------------------------------------------------
# Smoke test entry point — `flipper-smoke` or `python -m flipper_mcp.bridge`.
# ---------------------------------------------------------------------------


def smoke() -> int:
    parser = argparse.ArgumentParser(description="Smoke test the Flipper USB bridge.")
    parser.add_argument(
        "--port",
        default=os.environ.get("FLIPPER_PORT"),
        help="Explicit serial device path. Default: auto-detect.",
    )
    parser.add_argument(
        "--cmd",
        default="device_info",
        help="CLI command to run. Default: device_info.",
    )
    args = parser.parse_args()

    # Same gate as the flipper_cli tool, so the shell can't sidestep it.
    from .safety import gate_raw_command

    try:
        gate_raw_command(args.cmd)
    except FlipperError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    try:
        bridge = FlipperBridge(port=args.port)
    except FlipperError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    print(f"connected: {bridge.port}")
    try:
        output = bridge.send(args.cmd)
    except FlipperError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        bridge.close()

    print(f"--- output of `{args.cmd}` ---")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(smoke())
