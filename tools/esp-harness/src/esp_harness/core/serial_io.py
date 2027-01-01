"""Non-interactive serial capture.

Read from a serial port for at most N seconds, or until a regex pattern matches,
whichever comes first. This is the primitive the `monitor` command builds on,
and the AI loop's "see what the device said" mechanism.

Critically: no terminal, no user input, no hanging. Open → drain → close → return.
"""

from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass

try:
    import serial  # type: ignore[import-untyped]
except ImportError as e:
    raise ImportError("pyserial is required. pip install pyserial") from e


@dataclass
class CaptureResult:
    text: str
    lines: list[str]
    elapsed_s: float
    matched_pattern: str | None  # regex source that triggered early exit, if any
    timed_out: bool  # True if we hit the timeout before matching anything


def open_serial(
    port: str,
    *,
    baud: int = 115200,
    read_timeout: float = 0.1,
    write_timeout: float = 1.0,
    no_reset: bool = True,
    settle_ms: int = 0,
    flush_input: bool = False,
) -> "serial.Serial":
    """Open a serial port with canonical ESP32-S3 no-reset DTR/RTS handling.

    Constructing Serial() with port=None lets us deassert DTR/RTS *before*
    open(), preventing USB-Serial/JTAG from rebooting the chip on connect.
    After open(), always clear RTS before DTR (or atomically via TIOCMBIC on
    POSIX): on macOS AppleUSBCDC, open() raises both DTR=1 and RTS=1, so
    dropping DTR first briefly hits (DTR=0, RTS=1) which pulses CHIP_RESET on
    ESP32-S3 USB-Serial/JTAG.
    """
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = baud
    ser.timeout = read_timeout
    ser.write_timeout = write_timeout
    if no_reset:
        # On POSIX/macOS, pyserial.Serial.open() applies _update_dtr_state() BEFORE
        # _update_rts_state(). Setting dtr=False before open() causes macOS AppleUSBCDC
        # (which raises DTR=1, RTS=1 on os.open()) to briefly hit (DTR=0, RTS=1) and
        # trigger CHIP_RESET on ESP32-S3 USB-Serial-JTAG. Keep DTR high while dropping
        # RTS during open(), then clear both bits atomically via TIOCMBIC.
        if sys.platform != "win32":
            ser.dtr = True
            ser.rts = False
        else:
            ser.rts = False
            ser.dtr = False
    ser.open()
    if no_reset:
        cleared_atomically = False
        try:
            import array
            import fcntl
            import termios

            if hasattr(termios, "TIOCMBIC") and hasattr(ser, "fileno"):
                bits = array.array("i", [termios.TIOCM_RTS | termios.TIOCM_DTR])
                fcntl.ioctl(ser.fileno(), termios.TIOCMBIC, bits, True)
                cleared_atomically = True
        except Exception:
            cleared_atomically = False
        if not cleared_atomically:
            try:
                ser.rts = False
                ser.dtr = False
            except Exception:
                pass
    if settle_ms > 0:
        time.sleep(settle_ms / 1000.0)
    if flush_input:
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
    return ser


def wait_ready(
    session,
    *,
    timeout: float = 10.0,
    poll_interval: float = 0.25,
) -> bool:
    """Poll `?ping` on an open ConsoleSession until `OK: pong` arrives.

    Replaces blind post-reboot `time.sleep()` waits and absorbs boot ROM /
    ESP_LOG lines that precede the first console reply.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.2, min(1.5, deadline - time.monotonic()))
        try:
            resp = session.send("?ping", timeout=remaining)
            if resp.ok and "pong" in resp.text:
                return True
        except Exception:
            pass
        sleep_s = min(poll_interval, max(0.0, deadline - time.monotonic()))
        if sleep_s > 0:
            time.sleep(sleep_s)
    return False


def capture(
    port: str,
    *,
    baud: int = 115200,
    seconds: float = 30.0,
    until: str | None = None,
    open_timeout: float = 5.0,
    poll_interval: float = 0.05,
    on_line=None,             # optional callback(str) -> None for live tee
    inject_bytes: bytes | None = None,  # write once just after opening
    inject_delay_ms: int = 100,         # short pause after open before injecting
    inject_repeat: int = 1,             # send the same bytes this many times
    inject_repeat_interval_ms: int = 500,  # gap between repeats
    no_reset: bool = True,              # keep DTR/RTS deasserted on open
) -> CaptureResult:
    """Open `port`, drain bytes for up to `seconds`, or until `until` regex matches.

    `until` is matched against accumulated text after each chunk, so multi-line
    patterns work (use `re.DOTALL`-friendly syntax if needed).

    If `inject_bytes` is given, those bytes are written once shortly after the
    port opens. This is used by the AI loop to synthesise a tap inside the
    same monitor session, since Windows COM ports are exclusive — separate
    tap + monitor processes can't share the device.

    Raises:
        serial.SerialException: port can't be opened (busy, missing, etc.)
    """
    pattern: re.Pattern[str] | None = re.compile(until) if until else None

    deadline = time.monotonic() + seconds

    ser = open_serial(
        port,
        baud=baud,
        read_timeout=poll_interval,
        write_timeout=0.5,
        no_reset=no_reset,
    )

    accumulated = ""
    lines: list[str] = []
    line_buf = ""
    matched: str | None = None
    timed_out = False

    start = time.monotonic()
    next_inject_at = (start + inject_delay_ms / 1000.0) if inject_bytes else None
    injections_remaining = inject_repeat if inject_bytes else 0
    try:
        while time.monotonic() < deadline:
            # Repeatable byte injection (fake taps into the firmware listener).
            if (inject_bytes is not None
                    and injections_remaining > 0
                    and next_inject_at is not None
                    and time.monotonic() >= next_inject_at):
                try:
                    ser.write(inject_bytes)
                    ser.flush()
                except Exception:
                    pass
                injections_remaining -= 1
                if injections_remaining > 0:
                    next_inject_at = time.monotonic() + inject_repeat_interval_ms / 1000.0
                else:
                    next_inject_at = None
            chunk = ser.read(4096)  # up to N bytes, returns after timeout
            if chunk:
                text = chunk.decode("utf-8", errors="replace")
                accumulated += text
                line_buf += text
                # split on newline, emit complete lines
                while "\n" in line_buf:
                    one, line_buf = line_buf.split("\n", 1)
                    one = one.rstrip("\r")
                    lines.append(one)
                    if on_line is not None:
                        on_line(one)

                if pattern is not None and pattern.search(accumulated):
                    matched = pattern.pattern
                    break
        else:
            timed_out = pattern is not None  # only "timed out" if we were waiting for a pattern

        # flush trailing partial line
        if line_buf:
            lines.append(line_buf.rstrip("\r"))
            if on_line is not None:
                on_line(line_buf.rstrip("\r"))
            accumulated_text = accumulated
        else:
            accumulated_text = accumulated
    finally:
        try:
            ser.close()
        except Exception:
            pass

    elapsed = time.monotonic() - start
    return CaptureResult(
        text=accumulated_text,
        lines=lines,
        elapsed_s=elapsed,
        matched_pattern=matched,
        timed_out=timed_out,
    )
