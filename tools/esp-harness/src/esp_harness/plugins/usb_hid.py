"""Capability plugin: `usb-hid` — drive ESP32 TinyUSB/BLE HID mouse & scroll simulators.

Designed for headless hardware-in-the-loop regression projects such as
`esp32-mos-mouse-test`: sends deterministic mouse move, wheel scroll,
multi-button press/release/click, and hardware-timed burst pulse trains over
`esp-harness-console` so host test suites can measure OS/app input response
with microsecond repeatability.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from esp_harness.core import board_lock, device_claim
from esp_harness.core.config import HarnessConfig, load_config
from esp_harness.core.console_session import ConsoleSession
from esp_harness.core.plugins import HarnessPlugin
from esp_harness.core.ports import resolve_port
from esp_harness.exit_codes import (
    CLAIM_BLOCKED,
    CLI_MISUSE,
    DEVICE_BUSY,
    GENERIC_ERROR,
    OK,
    VERIFY_FAILED,
)
from esp_harness.output import Output

BUTTON_CHOICES = ["left", "right", "middle", "back", "forward", "1", "2", "3", "4", "5", "6", "7", "8"]


def _register_cli(sub: Any, add_common_flags: Any) -> None:
    p = sub.add_parser(
        "hid",
        help="Drive an ESP32 USB-HID / BLE-HID simulator over console (move/scroll/down/up/release/buttons/click/burst/stop/status).",
    )
    p.add_argument("--port", default=None, help="Control serial port (default: hardware.local.json / auto).")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--timeout", type=float, default=5.0)
    p.add_argument("--claim-token", default=None, help="Claim token when device has an active standing claim.")
    hsub = p.add_subparsers(dest="hid_sub", metavar="<action>")
    hsub.required = True

    st = hsub.add_parser("status", help="Query HID transport readiness and event counters.")
    add_common_flags(st)

    mv = hsub.add_parser("move", help="Inject relative pointer movement (dx, dy).")
    mv.add_argument("dx", type=int)
    mv.add_argument("dy", type=int)
    add_common_flags(mv)

    sc = hsub.add_parser("scroll", help="Inject mouse wheel scroll (vertical, optional horizontal).")
    sc.add_argument("wheel", type=int, help="Vertical wheel delta.")
    sc.add_argument("pan", type=int, nargs="?", default=0, help="Horizontal pan delta.")
    add_common_flags(sc)

    dn = hsub.add_parser("down", help="Press and hold a mouse button (left/right/middle/back/forward/1..8).")
    dn.add_argument("button", choices=BUTTON_CHOICES)
    add_common_flags(dn)

    up = hsub.add_parser("up", help="Release a held mouse button (left/right/middle/back/forward/1..8).")
    up.add_argument("button", choices=BUTTON_CHOICES)
    add_common_flags(up)

    rel = hsub.add_parser("release", help="Release all held mouse buttons.")
    add_common_flags(rel)

    bm = hsub.add_parser("buttons", help="Set exact 8-bit mouse button bitmask (decimal or 0x hex).")
    bm.add_argument("mask", help="Button bitmask (0..255, e.g. 0x18 for back+forward).")
    add_common_flags(bm)

    cl = hsub.add_parser("click", help="Inject mouse button click.")
    cl.add_argument("button", choices=BUTTON_CHOICES, default="left", nargs="?")
    cl.add_argument("--hold-ms", type=int, default=20)
    add_common_flags(cl)

    br = hsub.add_parser("burst", help="Emit a deterministic hardware-timed scroll pulse train.")
    br.add_argument("--count", type=int, required=True, help="Number of wheel ticks (1..1000).")
    br.add_argument("--delta", type=int, default=-1, help="Per-tick wheel delta.")
    br.add_argument("--interval-ms", type=int, default=16, help="Interval between ticks in milliseconds.")
    br.add_argument("--async", dest="async_mode", action="store_true", help="Run burst in firmware worker task and return immediately.")
    add_common_flags(br)

    sp = hsub.add_parser("stop", help="Cancel an in-flight asynchronous burst.")
    add_common_flags(sp)

    add_common_flags(p)


def build_hid_command(args: argparse.Namespace) -> str:
    """Format canonical `esp-harness-hid` firmware console command string."""
    action = getattr(args, "hid_sub", "")
    if action == "status":
        return "hid ?status"
    if action == "move":
        return f"hid move {int(args.dx)} {int(args.dy)}"
    if action == "scroll":
        return f"hid scroll {int(args.wheel)} {int(args.pan)}"
    if action == "down":
        return f"hid down {args.button}"
    if action == "up":
        return f"hid up {args.button}"
    if action == "release":
        return "hid release"
    if action == "buttons":
        return f"hid buttons {args.mask}"
    if action == "click":
        return f"hid click {args.button} {int(args.hold_ms)}"
    if action == "burst":
        base = f"hid burst {int(args.count)} {int(args.delta)} {int(args.interval_ms)}"
        return f"{base} async" if getattr(args, "async_mode", False) else base
    if action == "stop":
        return "hid stop"
    raise ValueError(f"Unknown hid subcommand: {action!r}")


def effective_hid_timeout(args: argparse.Namespace) -> float:
    """Scale serial reply timeout automatically for long synchronous bursts or holds."""
    base = float(getattr(args, "timeout", 5.0))
    action = getattr(args, "hid_sub", "")
    if action == "burst" and not getattr(args, "async_mode", False):
        count = max(1, int(getattr(args, "count", 1)))
        interval_ms = max(0, int(getattr(args, "interval_ms", 0)))
        return max(base, (count * interval_ms) / 1000.0 + 3.0)
    if action == "click":
        hold_ms = max(0, int(getattr(args, "hold_ms", 0)))
        return max(base, hold_ms / 1000.0 + 3.0)
    return base


def _run_hid(args: argparse.Namespace, output: Output) -> int:
    cfg = load_config()
    port, pcode = resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        project_dir=cfg.config_path if cfg else None,
        endpoint="console",
        output=output,
    )
    if port is None:
        return pcode
    try:
        line = build_hid_command(args)
    except ValueError as exc:
        output.failure(exit_code=CLI_MISUSE, error=str(exc))
        return CLI_MISUSE

    claim_ids = [x for x in (cfg.board if cfg else None, port) if x]
    try:
        device_claim.enforce_if_claimed(
            claim_ids,
            token=getattr(args, "claim_token", None),
            what=f"run `{line}`",
        )
    except device_claim.DeviceClaimConflict as exc:
        output.failure(exit_code=CLAIM_BLOCKED, error=str(exc), details={"active_claim": exc.active_claim})
        return CLAIM_BLOCKED

    timeout_s = effective_hid_timeout(args)
    try:
        with board_lock.board_lock(port, purpose=f"hid:{getattr(args, 'hid_sub', '')}", root=cfg.config_path if cfg else None):
            with ConsoleSession(port, baud=int(getattr(args, "baud", 115200))) as session:
                resp = session.send(line, timeout=timeout_s)
    except (board_lock.BoardBusy, board_lock.BoardReserved) as exc:
        output.failure(exit_code=DEVICE_BUSY, error=str(exc))
        return DEVICE_BUSY
    except Exception as exc:
        output.failure(exit_code=GENERIC_ERROR, error=f"hid serial error: {exc}")
        return GENERIC_ERROR

    if not resp.ok:
        output.failure(
            exit_code=GENERIC_ERROR,
            error=f"Device rejected `{line}`: {resp.text}",
            details={"port": port, "command": line, "reply": resp.text},
        )
        return GENERIC_ERROR

    parsed: Any = resp.text
    try:
        parsed = json.loads(resp.text)
    except Exception:
        pass
    output.success(
        {"port": port, "command": line, "reply": parsed, "events": resp.events},
        human=f"hid OK ({line}): {resp.text}",
    )
    return OK


def _verify_hid_ready(args: argparse.Namespace, cfg: HarnessConfig | None, output: Output) -> int:
    """Verifier asserting the HID simulator firmware is online and mounted."""
    port, pcode = resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        project_dir=cfg.config_path if cfg else None,
        endpoint="console",
        output=output,
    )
    if port is None:
        return pcode
    try:
        with board_lock.board_lock(port, purpose="verify:hid-ready", root=cfg.config_path if cfg else None):
            with ConsoleSession(port, baud=115200) as session:
                resp = session.send("hid ?status", timeout=3.0)
        if not resp.ok:
            output.failure(exit_code=VERIFY_FAILED, error=f"hid ?status failed: {resp.text}")
            return VERIFY_FAILED
        data = json.loads(resp.text) if resp.text.startswith("{") else {"raw": resp.text}
        if isinstance(data, dict) and data.get("mounted") is False:
            output.failure(exit_code=VERIFY_FAILED, error="USB/BLE HID endpoint is not mounted on host", details=data)
            return VERIFY_FAILED
        output.success({"status": "pass", "verifier": "hid-ready", "hid": data}, human="HID verifier passed")
        return OK
    except (board_lock.BoardBusy, board_lock.BoardReserved) as exc:
        output.failure(exit_code=DEVICE_BUSY, error=str(exc))
        return DEVICE_BUSY
    except Exception as exc:
        output.failure(exit_code=VERIFY_FAILED, error=f"HID verification error: {exc}")
        return VERIFY_FAILED


def _doctor_checks(cfg: HarnessConfig | None) -> list[dict[str, Any]]:
    if sys.platform != "darwin":
        return []
    active = bool(cfg is not None and (cfg.has_capability("usb-hid") or cfg.has_capability("ble-hid")))
    return [
        {
            "name": "macos-usb-accessory-policy",
            "status": "warn" if active else "ok",
            "required": False,
            "plugin": "usb-hid",
            "note": (
                "Apple Silicon macOS blocks new/changed USB VID:PID devices with 'Allow accessory to connect?' dialogs. "
                "For unattended USB-HID automation, keep one fixed USB VID:PID in routine tests and set "
                "System Settings > Privacy & Security > Allow accessories to connect -> Always (or Automatically When Unlocked)."
            ),
        }
    ]


def _dispatch(cmd_name: str, args: argparse.Namespace, output: Output) -> int | None:
    if cmd_name == "hid":
        return _run_hid(args, output)
    return None


PLUGIN = HarnessPlugin(
    plugin_id="usb-hid",
    version="4.0.0",
    description="Zero-LVGL TinyUSB/BLE HID mouse, wheel, multi-button, and deterministic pulse-train stimulus controller.",
    capabilities=("usb-hid", "ble-hid", "hid"),
    cmake_components=("components/esp-harness-hid",),
    manifest_commands=(
        {
            "name": "hid",
            "summary": "Drive an ESP32 USB-HID / BLE-HID simulator (status/move/scroll/down/up/release/buttons/click/burst/stop).",
            "args": ["status | move DX DY | scroll WHEEL [PAN] | down/up/click BTN | release | buttons MASK | burst --count N [--async] | stop"],
            "exit_codes": [0, 1, 2, 10, 11, 14],
            "layer": "plugin",
            "plugin": "usb-hid",
        },
    ),
    register_cli=_register_cli,
    dispatch=_dispatch,
    verifiers={"hid-ready": _verify_hid_ready},
    doctor_checks=_doctor_checks,
)
