"""Capability plugin: `display-fb` — zero-LVGL, zero-Pillow framebuffer capture & visual gate.

Provides `esp-harness fb-capture` and verifier `fb-inspect` for any target that
renders pixels without LVGL (e.g. raw `esp_lcd` status screens using
`components/esp-harness-fb`). Uses pure Python stdlib (`zlib` + `struct`) to
encode PNGs so core microkernel dependencies stay strictly `pyserial`-only.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import re
import struct
import time
import zlib
from pathlib import Path
from typing import Any

from esp_harness.core import board_lock, device_claim
from esp_harness.core.config import HarnessConfig, load_config
from esp_harness.core.console_session import ConsoleSession
from esp_harness.core.plugins import HarnessPlugin
from esp_harness.core.ports import resolve_port
from esp_harness.exit_codes import (
    CLAIM_BLOCKED,
    DEVICE_BUSY,
    GENERIC_ERROR,
    OK,
    VERIFY_FAILED,
)
from esp_harness.output import Output

_META_RE = re.compile(r"w=(?P<w>\d+)\s+h=(?P<h>\d+)\s+fmt=(?P<fmt>\S+)\s+bytes=(?P<bytes>\d+)")


def rgb565le_to_rgb888(data: bytes, w: int, h: int) -> bytes:
    """Decode little-endian RGB565 bytes to 24-bit RGB888."""
    n = w * h
    needed = n * 2
    if len(data) < needed:
        data = data + b"\x00" * (needed - len(data))
    out = bytearray(n * 3)
    for i in range(n):
        lo = data[i * 2]
        hi = data[i * 2 + 1]
        v = (hi << 8) | lo
        r5 = (v >> 11) & 0x1F
        g6 = (v >> 5) & 0x3F
        b5 = v & 0x1F
        out[i * 3] = (r5 << 3) | (r5 >> 2)
        out[i * 3 + 1] = (g6 << 2) | (g6 >> 4)
        out[i * 3 + 2] = (b5 << 3) | (b5 >> 2)
    return bytes(out)


def write_png_rgb888(path: Path, w: int, h: int, rgb: bytes) -> str:
    """Write a valid 24-bit RGB PNG using Python stdlib only (zero Pillow dependency).

    Returns the SHA-256 hex digest of the written PNG file.
    """
    if w <= 0 or h <= 0 or len(rgb) != w * h * 3:
        raise ValueError(f"Invalid RGB888 buffer length {len(rgb)} for {w}x{h}")

    def _chunk(chunk_type: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)

    stride = w * 3
    raw_rows = bytearray()
    for y in range(h):
        raw_rows.append(0)  # PNG filter type 0 (None)
        raw_rows.extend(rgb[y * stride : (y + 1) * stride])

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)  # 8-bit truecolor RGB
    idat = zlib.compress(bytes(raw_rows), level=6)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)
    return hashlib.sha256(png_bytes).hexdigest()


def analyze_rgb888(rgb: bytes, w: int, h: int) -> dict[str, Any]:
    """Compute mechanical visual diagnostics (non-black ratio, bbox, horizontal bands)."""
    total = w * h
    non_black = 0
    min_x, min_y = w, h
    max_x, max_y = -1, -1
    row_active: list[bool] = [False] * h

    for y in range(h):
        row_off = y * w * 3
        active = False
        for x in range(w):
            p = row_off + x * 3
            if rgb[p] > 12 or rgb[p + 1] > 12 or rgb[p + 2] > 12:
                non_black += 1
                active = True
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
        row_active[y] = active

    bands: list[list[int]] = []
    in_band = False
    band_start = 0
    for y, active in enumerate(row_active):
        if active and not in_band:
            in_band = True
            band_start = y
        elif not active and in_band:
            in_band = False
            bands.append([band_start, y - 1])
    if in_band:
        bands.append([band_start, h - 1])

    bbox = [min_x, min_y, max_x, max_y] if non_black > 0 else None
    return {
        "width": w,
        "height": h,
        "non_black_pixels": non_black,
        "non_black_ratio": round(non_black / total, 4) if total else 0.0,
        "content_bbox": bbox,
        "horizontal_band_count": len(bands),
        "horizontal_bands": bands,
    }


def _register_cli(sub: Any, add_common_flags: Any) -> None:
    p = sub.add_parser(
        "fb-capture",
        help="Capture zero-LVGL RGB565LE framebuffer (`?dump`) to PNG without Pillow and report layout diagnostics.",
    )
    p.add_argument("--port", default=None, help="Serial port (default: hardware.local.json / auto).")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--out", type=Path, default=Path(".harness/latest_screen.png"), help="Output PNG path.")
    p.add_argument("--size", type=int, default=180, help="Target width sent via `?dump w=N` (default: 180).")
    p.add_argument("--timeout", type=float, default=None, help="Reply timeout in seconds (auto-scaled if omitted).")
    p.add_argument("--claim-token", default=None, help="Claim token when device holds an active standing claim.")
    add_common_flags(p)


def capture_framebuffer_png(
    *,
    port: str,
    out_path: Path,
    size: int = 180,
    baud: int = 115200,
    timeout: float | None = None,
    lock_root: Path | None = None,
) -> dict[str, Any]:
    """Pull `?dump w=<size>` over serial, decode RGB565LE, write stdlib PNG, and return diagnostics."""
    if timeout is None:
        raw_bytes = size * size * 2
        timeout = max(5.0, 2.5 + raw_bytes * 0.00018)

    started = time.monotonic()
    with board_lock.board_lock(port, purpose="fb-capture", root=lock_root):
        with ConsoleSession(port, baud=baud) as session:
            resp = session.send(f"?dump w={size}", timeout=timeout, expect_payload="DUMP")

    if not resp.ok:
        raise RuntimeError(f"Firmware rejected `?dump w={size}`: {resp.text}")
    if not resp.payload:
        raise RuntimeError("No DUMP_BEGIN..DUMP_END payload received from firmware")

    meta_text = f"{resp.text} {resp.payload_meta or ''}"
    m = _META_RE.search(meta_text)
    if not m:
        raise RuntimeError(f"Missing w/h/fmt/bytes metadata in ?dump reply: {meta_text!r}")

    w = int(m.group("w"))
    h = int(m.group("h"))
    fmt = m.group("fmt")
    expected_bytes = int(m.group("bytes"))

    b64_clean = re.sub(rb"\s+", b"", resp.payload)
    raw = base64.b64decode(b64_clean)
    rgb = rgb565le_to_rgb888(raw, w, h)
    resolved_out = out_path.resolve()
    sha256 = write_png_rgb888(resolved_out, w, h, rgb)
    diag = analyze_rgb888(rgb, w, h)

    return {
        "port": port,
        "out": str(resolved_out),
        "sha256": sha256,
        "fmt": fmt,
        "received_bytes": len(raw),
        "expected_bytes": expected_bytes,
        "truncated": len(raw) < expected_bytes,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "visual_inspection_required": True,
        "diagnostics": diag,
    }


def _run_fb_capture(args: argparse.Namespace, output: Output) -> int:
    cfg = load_config()
    port, pcode = resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        endpoint="console",
        project_dir=cfg.config_path if cfg else None,
        output=output,
    )
    if port is None:
        return pcode

    claim_ids = [x for x in (cfg.board if cfg else None, port) if x]
    try:
        device_claim.enforce_if_claimed(
            claim_ids,
            token=getattr(args, "claim_token", None),
            what="capture framebuffer",
        )
    except device_claim.DeviceClaimConflict as exc:
        output.failure(exit_code=CLAIM_BLOCKED, error=str(exc), details={"active_claim": exc.active_claim})
        return CLAIM_BLOCKED

    try:
        res = capture_framebuffer_png(
            port=port,
            out_path=args.out,
            size=int(args.size),
            baud=int(args.baud),
            timeout=args.timeout,
            lock_root=cfg.config_path if cfg else None,
        )
    except (board_lock.BoardBusy, board_lock.BoardReserved) as exc:
        output.failure(exit_code=DEVICE_BUSY, error=str(exc), details={"port": port})
        return DEVICE_BUSY
    except Exception as exc:
        output.failure(exit_code=GENERIC_ERROR, error=f"fb-capture failed: {exc}", details={"port": port})
        return GENERIC_ERROR

    diag = res["diagnostics"]
    output.success(
        res,
        human=(
            f"Captured {diag['width']}x{diag['height']} PNG -> {res['out']} "
            f"(non_black={diag['non_black_pixels']}, bands={diag['horizontal_band_count']}, "
            f"elapsed={res['elapsed_ms']}ms). Inspect the PNG visually."
        ),
    )
    return OK


def _verify_fb_inspect(args: argparse.Namespace, cfg: HarnessConfig | None, output: Output) -> int:
    """Verifier pulling a live `?dump` PNG, failing if blank/truncated, and returning image path for visual review."""
    port, pcode = resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        endpoint="console",
        project_dir=cfg.config_path if cfg else None,
        output=output,
    )
    if port is None:
        return pcode

    out_path = Path(getattr(args, "out", None) or (cfg.config_path / ".harness" / "latest_screen.png" if cfg else Path(".harness/latest_screen.png")))
    size = int(getattr(args, "size", None) or 180)
    try:
        res = capture_framebuffer_png(
            port=port,
            out_path=out_path,
            size=size,
            lock_root=cfg.config_path if cfg else None,
        )
    except Exception as exc:
        output.failure(exit_code=VERIFY_FAILED, error=f"fb-inspect capture failed: {exc}")
        return VERIFY_FAILED

    diag = res["diagnostics"]
    if res["truncated"]:
        output.failure(
            exit_code=VERIFY_FAILED,
            error=f"Framebuffer dump truncated ({res['received_bytes']}/{res['expected_bytes']} bytes)",
            details=res,
        )
        return VERIFY_FAILED
    if diag["non_black_pixels"] == 0:
        output.failure(
            exit_code=VERIFY_FAILED,
            error="Captured framebuffer is completely blank (0 non-black pixels)",
            details=res,
        )
        return VERIFY_FAILED

    output.success(
        {"status": "pass", "verifier": "fb-inspect", **res},
        human=f"fb-inspect PASS: {res['out']} ({diag['horizontal_band_count']} bands) — visually inspect PNG",
    )
    return OK


def _dispatch(cmd_name: str, args: argparse.Namespace, output: Output) -> int | None:
    if cmd_name == "fb-capture":
        return _run_fb_capture(args, output)
    return None


PLUGIN = HarnessPlugin(
    plugin_id="display-fb",
    version="4.0.0",
    description="Zero-LVGL, zero-Pillow framebuffer capture (`?dump` -> PNG) and visual layout sanity verifier.",
    capabilities=("display-fb", "status-display"),
    cmake_components=("components/esp-harness-fb",),
    manifest_commands=(
        {
            "name": "fb-capture",
            "summary": "Capture a zero-LVGL RGB565LE framebuffer (`?dump`) to PNG without Pillow and report layout diagnostics.",
            "args": ["--out PATH.png", "[--size N]", "[--port PORT]"],
            "exit_codes": [0, 1, 10, 11, 14],
            "layer": "plugin",
            "plugin": "display-fb",
        },
    ),
    register_cli=_register_cli,
    dispatch=_dispatch,
    verifiers={"fb-inspect": _verify_fb_inspect},
)
