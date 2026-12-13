"""Higher-level UI automation helpers.

The Flipper's CLI exposes a synthetic-input primitive (``input send <key>
<type>``) which lets an agent drive the on-device UI the same way a human
would with the button pad. Building on top of that, this module adds:

- Key alias normalization (``u`` -> ``up``, ``l`` -> ``left``, etc.)
- ``press_key`` / ``hold_key`` helpers that wrap single-button actions
- ``run_sequence`` to execute a mini-DSL like ``"ok,down,long:ok,wait:0.5,back"``
- Workflow macros for launching on-device apps and navigating into common
  reading modes (Sub-GHz Read, NFC Read, Infrared Learn) via ``loader open``
  plus a deterministic chain of button presses

Results echo the CLI output, which is usually empty: ``input send`` is
silent on success.

Short and long presses are sent as ``press`` + ``short``/``long`` +
``release``, the order real buttons produce. Stock and Unleashed firmware
publish exactly the one event named on the command line, and the GUI's view
dispatcher drops a ``short`` or ``long`` that no ``press`` preceded, so a bare
``input send ok short`` does nothing there. Momentum adds the press and
release itself; the extra pair is harmless because the dispatcher ignores a
press or release that does not change the key's state.
"""

from __future__ import annotations

import time
from typing import Literal, Protocol


class CliSender(Protocol):
    """The one bridge method the UI helpers need; tests pass a fake."""

    def send(self, cmd: str, timeout: float = 10.0, quiet_ms: int = 300) -> str: ...


Step = tuple[Literal["wait"], float] | tuple[Literal["key"], tuple[str, str]]

# -- key normalization -----------------------------------------------------

_CANONICAL_KEYS = {"up", "down", "left", "right", "ok", "back"}

_KEY_ALIASES = {
    "u": "up",
    "d": "down",
    "l": "left",
    "r": "right",
    "center": "ok",
    "enter": "ok",
    "return": "ok",
    "b": "back",
    "esc": "back",
    "escape": "back",
}


class UIError(ValueError):
    pass


def normalize_key(key: str) -> str:
    """Return the canonical Flipper input-key name for an alias.

    Accepts any of ``up|down|left|right|ok|back`` or the common shorthand
    forms (``u``, ``d``, ``enter``, ``esc``, ...).
    """
    k = key.strip().lower()
    if k in _CANONICAL_KEYS:
        return k
    if k in _KEY_ALIASES:
        return _KEY_ALIASES[k]
    raise UIError(f"Unknown Flipper input key: {key!r}. Use one of {sorted(_CANONICAL_KEYS)}.")


# -- single-key helpers ----------------------------------------------------


def _send_input(bridge: CliSender, key: str, press_type: str) -> str:
    """Send one input event, wrapping short/long in press and release."""
    if press_type not in {"short", "long"}:
        return bridge.send(f"input send {key} {press_type}")
    bridge.send(f"input send {key} press")
    out = bridge.send(f"input send {key} {press_type}")
    bridge.send(f"input send {key} release")
    return out


def press_key(bridge: CliSender, key: str, press_type: str = "short") -> str:
    """Send a single synthetic keypress through the Flipper CLI.

    press_type: one of ``short`` | ``long`` | ``press`` | ``release``.
    ``short`` is a full press-and-release (the common case).
    """
    canonical = normalize_key(key)
    if press_type not in {"short", "long", "press", "release"}:
        raise UIError(
            f"Unknown press type: {press_type!r}. Use 'short' | 'long' | 'press' | 'release'."
        )
    return _send_input(bridge, canonical, press_type)


def hold_key(bridge: CliSender, key: str, duration_s: float) -> str:
    """Hold a key down for ``duration_s`` seconds, then release.

    Uses explicit ``press`` + ``release`` events around a wall-clock sleep,
    so the firmware receives a genuine "hold" rather than a ``long`` event
    (which has fixed firmware-defined timing).
    """
    canonical = normalize_key(key)
    _check_wait(duration_s)
    bridge.send(f"input send {canonical} press")
    time.sleep(duration_s)
    return bridge.send(f"input send {canonical} release")


# Tool calls hold the device lock, so a long wait blocks every other tool.
_MAX_WAIT_S = 30.0


def _check_wait(seconds: float) -> None:
    if not 0 <= seconds <= _MAX_WAIT_S:
        raise UIError(f"Waits must be between 0 and {_MAX_WAIT_S:g} seconds, got {seconds:g}.")


# -- sequence DSL ----------------------------------------------------------


def parse_sequence(seq: str) -> list[Step]:
    """Parse a mini-DSL sequence string into (op, arg) tuples.

    Syntax (comma-separated steps):
      - ``ok``                 short press OK
      - ``long:ok``            long press OK
      - ``press:down``         press-only (no release) event for Down
      - ``release:down``       release-only event
      - ``wait:0.5``           wall-clock delay in seconds
    """
    out: list[Step] = []
    for raw in seq.split(","):
        tok = raw.strip()
        if not tok:
            continue
        if ":" in tok:
            prefix, rest = tok.split(":", 1)
            prefix = prefix.strip().lower()
            rest = rest.strip()
            if prefix == "wait":
                try:
                    seconds = float(rest)
                except ValueError as e:
                    raise UIError(f"wait: expected a number, got {rest!r}") from e
                _check_wait(seconds)
                out.append(("wait", seconds))
                continue
            if prefix in {"short", "long", "press", "release"}:
                out.append(("key", (normalize_key(rest), prefix)))
                continue
            raise UIError(f"Unknown sequence prefix: {prefix!r} in {tok!r}")
        out.append(("key", (normalize_key(tok), "short")))
    return out


def run_sequence(
    bridge: CliSender,
    sequence: str,
    step_delay_s: float = 0.05,
) -> list[str]:
    """Execute a sequence-DSL string against the Flipper.

    ``step_delay_s`` pauses between each step so the firmware's event loop
    can process the previous event before the next arrives. 50ms is enough
    in practice for stock firmware.
    """
    steps = parse_sequence(sequence)
    results: list[str] = []
    for step in steps:
        if step[0] == "wait":
            time.sleep(step[1])
            results.append(f"waited {step[1]}s")
            continue
        key, ptype = step[1]
        results.append(_send_input(bridge, key, ptype))
        time.sleep(step_delay_s)
    return results


# -- workflow macros -------------------------------------------------------
#
# Each macro launches a known on-device app, waits for it to render, and
# then navigates into a specific submode via `input send`, using button
# chains worked out by hand on hardware.
#
# All macros are "best effort": if a firmware's menu order has shifted
# they may land on the wrong submode. The agent can always verify via
# ``loader_info`` and any domain probe (``subghz rx`` will error with
# "app open" while the radio is claimed).


def _launch_and_wait(
    bridge: CliSender,
    app_id: str,
    launch_settle_s: float = 0.4,
) -> str:
    if bridge.send("loader info").strip() != "No application is running":
        raise UIError(
            "An app is still running. Close it and verify the main screen before launching."
        )
    raw = bridge.send(f"loader open {app_id}", timeout=10.0)
    time.sleep(launch_settle_s)
    return raw


def subghz_read_start_ui(
    bridge: CliSender,
) -> dict:
    """Launch Sub-GHz → navigate to Read (first menu item) → start listening.

    Returns a struct describing the steps taken and the final ``loader_info``
    state. The Flipper remembers its last-used frequency, so this enters
    Read at whatever frequency was configured last.
    """
    launch = _launch_and_wait(bridge, "Sub-GHz")
    seq_out = run_sequence(bridge, "ok")
    info = bridge.send("loader info")
    return {
        "app": "Sub-GHz",
        "loader_open": launch,
        "input_sequence_results": seq_out,
        "loader_info": info,
        "note": "Entered Read via 'ok' on the default-highlighted first menu item.",
    }


def nfc_read_start_ui(bridge: CliSender) -> dict:
    """Launch NFC → navigate to Read (first menu item)."""
    launch = _launch_and_wait(bridge, "NFC")
    seq_out = run_sequence(bridge, "ok")
    info = bridge.send("loader info")
    return {
        "app": "NFC",
        "loader_open": launch,
        "input_sequence_results": seq_out,
        "loader_info": info,
    }


def infrared_learn_start_ui(bridge: CliSender) -> dict:
    """Launch Infrared → navigate to Learn New Remote."""
    launch = _launch_and_wait(bridge, "Infrared")
    # Infrared app main menu: Universal Remotes, Learn New Remote, Saved.
    # "Learn" is typically the 2nd item; pattern: down, ok.
    seq_out = run_sequence(bridge, "down,ok")
    info = bridge.send("loader info")
    return {
        "app": "Infrared",
        "loader_open": launch,
        "input_sequence_results": seq_out,
        "loader_info": info,
        "note": (
            "Navigated 'down, ok' to reach Learn New Remote. If your "
            "firmware's menu order differs, the agent can inspect "
            "loader_info and re-navigate via input_sequence."
        ),
    }


def close_any_running_app(bridge: CliSender) -> dict:
    """Safely close whatever app is running on the Flipper.

    Useful as a prologue to workflow macros that assume a clean state, or
    as an epilogue that restores the main screen so LED / vibro / direct
    radio commands can run again.
    """
    before = bridge.send("loader info")
    if before.strip() == "No application is running":
        return {"before": before, "close_result": "", "after": before}
    closed = bridge.send("loader close")
    deadline = time.monotonic() + 3.0
    while True:
        after = bridge.send("loader info")
        if after.strip() == "No application is running":
            return {"before": before, "close_result": closed, "after": after}
        if time.monotonic() >= deadline:
            raise UIError(
                "The app is still running after loader close. "
                "Press Back on the device and verify the main screen before continuing."
            )
        time.sleep(0.1)
