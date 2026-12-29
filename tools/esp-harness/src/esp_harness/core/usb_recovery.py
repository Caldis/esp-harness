"""Software USB-Serial-JTAG ROM recovery and chip MAC verification without flash writes.

Eliminates manual replug / BOOT-button prompts on stuck or crash-looping ESP32-S3
devices: opens ONE descriptor with DTR/RTS deasserted, issues a single USB-JTAG
download-mode reset, waits 0.2 s, performs ROM `no-reset` sync, and reads/verifies
the chip MAC. Leaves the chip cleanly in ROM ready for `flash`.
"""
from __future__ import annotations

import datetime
import io
import time
from contextlib import redirect_stderr, redirect_stdout
from typing import Any, Callable

from esp_harness.core.hardware_registry import normalize_mac
from esp_harness.core.serial_io import open_serial

SCHEMA = "esp-harness-usb-recovery/v1"
SETTLE_SECONDS = 0.2


def _default_backend() -> tuple[Any, Any]:
    try:
        from esptool.reset import USBJTAGSerialReset  # type: ignore[import-not-found]
        from esptool.targets.esp32s3 import ESP32S3ROM  # type: ignore[import-not-found]

        return (lambda conn: USBJTAGSerialReset(conn)()), ESP32S3ROM
    except ImportError:
        try:
            from esp_pylib.serial_reset import usb_jtag_bootloader_reset  # type: ignore[import-not-found]
            from esptool.targets.esp32s3 import ESP32S3ROM  # type: ignore[import-not-found]

            return usb_jtag_bootloader_reset, ESP32S3ROM
        except ImportError as exc:
            raise RuntimeError(
                "esptool is required for `recover`. Install with: pip install 'esp-harness[flash]'"
            ) from exc


def recover_usb_jtag(
    port: str,
    *,
    expected_mac: str | None = None,
    baud: int = 115200,
    settle_seconds: float = SETTLE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    serial_opener: Callable[..., Any] = open_serial,
    backend_loader: Callable[[], tuple[Any, Any]] = _default_backend,
) -> dict[str, Any]:
    """Perform one safe no-reset open, USB-JTAG download reset, ROM sync, and MAC read."""
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "port": port,
        "ok": False,
        "status": "failed",
        "writes_flash": False,
        "reset_sequences": 0,
        "connect_attempts": 0,
        "rom_preserved": False,
        "expected_mac": normalize_mac(expected_mac) if expected_mac else None,
        "observed_mac": None,
        "mac_match": None,
        "stage": "dependencies",
        "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    transcript = io.StringIO()
    conn: Any = None
    try:
        reset_fn, rom_factory = backend_loader()
        result["stage"] = "safe-open"
        conn = serial_opener(port, baud=baud, read_timeout=0.1, write_timeout=1.0, no_reset=True)

        result["stage"] = "usb-sequence"
        result["reset_sequences"] = 1
        with redirect_stdout(transcript), redirect_stderr(transcript):
            reset_fn(conn)
            result["stage"] = "settle"
            sleep(settle_seconds)
            result["stage"] = "rom-sync"
            rom = rom_factory(conn)
            result["connect_attempts"] = 1
            rom.connect(mode="no-reset", attempts=1)
            result["stage"] = "mac-read"
            raw_mac = rom.read_mac()

        observed = ":".join(f"{b:02x}" for b in raw_mac)
        result["observed_mac"] = observed
        result["rom_preserved"] = True
        if expected_mac:
            matched = observed.lower() == normalize_mac(expected_mac).lower()
            result["mac_match"] = matched
            if not matched:
                result["status"] = "blocked"
                result["error"] = f"MAC mismatch: expected {result['expected_mac']}, observed {observed}"
                return result
        result["ok"] = True
        result["status"] = "passed"
        result["stage"] = "done"
        return result
    except Exception as exc:
        result["error"] = str(exc)
        return result
    finally:
        result["transcript"] = transcript.getvalue()
        if conn is not None:
            try:
                conn.close()
            except Exception as close_err:
                result["close_error"] = str(close_err)
                result["rom_preserved"] = False
