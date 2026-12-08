"""Host-side raw-stream USB OTA pusher matching `components/esp-harness-ota`.

Protocol (see `components/esp-harness-ota/src/fw_update_console.c`):
  1. Host validates image header (`0xE9` magic + `esp_app_desc_t` magic `0xABCD5432`)
     and computes SHA-256 of the binary.
  2. Host sends: ``ota begin <bytes> <sha256_hex> [hold_ms]``
  3. Device erases target OTA partition and replies:
     ``OK: update prepared slot=... tag=OTA_READY``
  4. Host streams raw image bytes keeping in-flight unacknowledged bytes <= 512 B
     (device emits a ``+\\n`` ACK every 512 bytes consumed so USB-Serial-JTAG's
     1 KB RX ring never overflows).
  5. Device verifies incremental SHA-256 + `esp_ota_end`, switches boot slot,
     emits ``OK: update complete ... tag=OTA_DONE``, and schedules reboot.
"""
from __future__ import annotations

import hashlib
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from esp_harness.core.serial_io import open_serial

APP_IMAGE_MAGIC = 0xE9
APP_DESC_OFFSET = 0x20
APP_DESC_MAGIC = 0xABCD5432
APP_DESC_BYTES = 256
APP_DESC_ELF_SHA256_OFFSET = 144

OTA_ACK_UNIT = 512


class OtaError(RuntimeError):
    """Raised when an OTA push fails or the device rejects the image."""


@dataclass
class ImageMetadata:
    path: Path
    size: int
    sha256: str
    elf_sha256: str


def inspect_app_image(bin_path: Path) -> ImageMetadata:
    """Validate an ESP-IDF `.bin` app image and extract its SHA-256 + embedded ELF SHA-256."""
    data = bin_path.read_bytes()
    if len(data) < APP_DESC_OFFSET + APP_DESC_BYTES:
        raise OtaError(f"Image too small ({len(data)} bytes): {bin_path}")
    if data[0] != APP_IMAGE_MAGIC:
        raise OtaError(f"Invalid ESP image magic 0x{data[0]:02x} (expected 0xE9)")
    (desc_magic,) = struct.unpack_from("<I", data, APP_DESC_OFFSET)
    if desc_magic != APP_DESC_MAGIC:
        raise OtaError(f"Invalid esp_app_desc_t magic 0x{desc_magic:08x}")
    elf_sha_off = APP_DESC_OFFSET + APP_DESC_ELF_SHA256_OFFSET
    elf_sha = data[elf_sha_off : elf_sha_off + 32].hex()
    return ImageMetadata(
        path=bin_path,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        elf_sha256=elf_sha,
    )


def push_ota_image(
    port: str,
    bin_path: Path,
    *,
    baud: int = 115200,
    hold_ms: int = 1200,
    prepare_timeout: float = 60.0,
    stream_timeout: float = 120.0,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict[str, object]:
    """Push `bin_path` to an `esp-harness-ota` device over USB-Serial/JTAG."""
    meta = inspect_app_image(bin_path)
    payload = bin_path.read_bytes()
    started = time.monotonic()

    ser = open_serial(
        port,
        baud=baud,
        read_timeout=0.1,
        write_timeout=2.0,
        no_reset=True,
        settle_ms=80,
        flush_input=True,
    )
    try:
        cmd = f"ota begin {meta.size} {meta.sha256} {hold_ms}\n"
        ser.write(cmd.encode("ascii"))
        ser.flush()

        # 1. Wait for OTA_READY (or ERR)
        prep_deadline = time.monotonic() + prepare_timeout
        line_buf = ""
        ready_line: str | None = None
        while time.monotonic() < prep_deadline:
            chunk = ser.read(1024)
            if not chunk:
                continue
            line_buf += chunk.decode("utf-8", errors="replace")
            while "\n" in line_buf:
                ln, line_buf = line_buf.split("\n", 1)
                ln = ln.rstrip("\r")
                if ln.startswith("ERR:"):
                    raise OtaError(f"Device refused ota begin: {ln}")
                if ln.startswith("OK:") and "tag=OTA_READY" in ln:
                    ready_line = ln
                    break
            if ready_line is not None:
                break
        if ready_line is None:
            raise OtaError(f"Timed out after {prepare_timeout}s waiting for OTA_READY")

        # 2. Stream raw binary with windowed '+' ACK flow control (<= 512 B unacked)
        sent = 0
        acked = 0
        stream_deadline = time.monotonic() + stream_timeout
        rx_buf = bytearray()
        final_ok: str | None = None

        while sent < meta.size:
            if time.monotonic() >= stream_deadline:
                raise OtaError(f"OTA stream timed out at {sent}/{meta.size} bytes")
            window = OTA_ACK_UNIT - (sent - acked)
            if window > 0:
                end = min(meta.size, sent + window)
                ser.write(payload[sent:end])
                ser.flush()
                sent = end
                if on_progress is not None:
                    on_progress(sent, meta.size)
            chunk = ser.read(256)
            if chunk:
                rx_buf.extend(chunk)
                while b"\n" in rx_buf:
                    nl = rx_buf.index(b"\n")
                    raw_ln = bytes(rx_buf[:nl]).rstrip(b"\r")
                    del rx_buf[: nl + 1]
                    if raw_ln == b"+":
                        acked += OTA_ACK_UNIT
                    else:
                        text = raw_ln.decode("utf-8", errors="replace")
                        if text.startswith("ERR:"):
                            raise OtaError(f"Device failed mid-stream: {text}")
                        if text.startswith("OK:") and "tag=OTA_DONE" in text:
                            final_ok = text

        # 3. Wait for OTA_DONE (or ERR)
        done_deadline = time.monotonic() + 30.0
        while final_ok is None and time.monotonic() < done_deadline:
            chunk = ser.read(512)
            if not chunk:
                continue
            rx_buf.extend(chunk)
            while b"\n" in rx_buf:
                nl = rx_buf.index(b"\n")
                raw_ln = bytes(rx_buf[:nl]).rstrip(b"\r")
                del rx_buf[: nl + 1]
                if raw_ln == b"+":
                    continue
                text = raw_ln.decode("utf-8", errors="replace")
                if text.startswith("ERR:"):
                    raise OtaError(f"Device failed OTA finalisation: {text}")
                if text.startswith("OK:") and "tag=OTA_DONE" in text:
                    final_ok = text
                    break

        if final_ok is None:
            raise OtaError("Timed out waiting for OTA_DONE")

        return {
            "port": port,
            "bytes": meta.size,
            "sha256": meta.sha256,
            "elf_sha256": meta.elf_sha256,
            "ready": ready_line,
            "done": final_ok,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    finally:
        try:
            ser.close()
        except Exception:
            pass
