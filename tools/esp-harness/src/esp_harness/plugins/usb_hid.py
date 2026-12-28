"""Capability plugin: `usb-hid` — drive ESP32 TinyUSB/BLE HID mouse & scroll simulators.

Designed for headless hardware-in-the-loop regression projects such as
`esp32-mos-mouse-test`: sends deterministic mouse move, wheel scroll, click,
and hardware-timed burst pulse trains over `esp-harness-console` so host test
suites can measure OS/app input response with microsecond repeatability.
"""
from __future__ import annotations

import argparse
import json
from typing import Any

from esp_harness.core.config import HarnessConfig, load_config
from esp_harness.core.console_session import ConsoleSession
from esp_harness.core.plugins import HarnessPlugin
from esp_harness.core.ports import resolve_port
from esp_harness.exit_codes import CLI_MISUSE, GENERIC_ERROR, OK, VERIFY_FAILED
from esp_harness.output import Output


def _register_cli(sub: Any, add_common_flags: Any) -> None:
    p = sub.add_parser(
        "hid",
        help="Drive an ESP32 USB-HID / BLE-HID simulator over console (move/scroll/click/burst/status).",
    )
    p.add_argument("--port", default=None, help="Control serial port (default: hardware.local.json / auto).")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--timeout", type=float, default=5.0)
    hsub = p.add_subparsers(dest="hid_sub", metavar="<action>")
    hsub.required = True

    st = hsub.add_parser("status", help="Query HID transport readiness and event counters.")
    add_common_flags(st)

    mv = hsub.add_parser("move", help="Inject relative pointer movement (dx, dy).")
    mv.add_argument("dx", type=int)
    mv.add_argument("dy", type=int)
    add_common_flags(mv)

    sc = hsub.add_parser("scroll", help="Inject mouse wheel scroll (vertical, optional horizontal).")
    sc.add_argument("wheel", type=int, help="Vertical wheel delta (-127..127).")
    sc.add_argument("pan", type=int, nargs="?", default=0, help="Horizontal pan delta (-127..127).")
    add_common_flags(sc)

    cl = hsub.add_parser("click", help="Inject mouse button click.")
    cl.add_argument("button", choices=["left", "right", "middle"], default="left", nargs="?")
    cl.add_argument("--hold-ms", type=int, default=20)
    add_common_flags(cl)

    br = hsub.add_parser("burst", help="Emit a deterministic hardware-timed scroll pulse train.")
    br.add_argument("--count", type=int, required=True, help="Number of wheel ticks.")
    br.add_argument("--delta", type=int, default=-1, help="Per-tick wheel delta (-127..127).")
    br.add_argument("--interval-ms", type=int, default=16, help="Interval between ticks in milliseconds.")
    add_common_flags(br)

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
    if action == "click":
        return f"hid click {args.button} {int(args.hold_ms)}"
    if action == "burst":
        return f"hid burst {int(args.count)} {int(args.delta)} {int(args.interval_ms)}"
    raise ValueError(f"Unknown hid subcommand: {action!r}")


def _run_hid(args: argparse.Namespace, output: Output) -> int:
    cfg = load_config()
    port, pcode = resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        project_dir=cfg.config_path if cfg else None,
        output=output,
    )
    if port is None:
        return pcode
    try:
        line = build_hid_command(args)
    except ValueError as exc:
        output.failure(exit_code=CLI_MISUSE, error=str(exc))
        return CLI_MISUSE

    try:
        with ConsoleSession(port, baud=int(getattr(args, "baud", 115200))) as session:
            resp = session.send(line, timeout=float(getattr(args, "timeout", 5.0)))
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
        output=output,
    )
    if port is None:
        return pcode
    try:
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
    except Exception as exc:
        output.failure(exit_code=VERIFY_FAILED, error=f"HID verification error: {exc}")
        return VERIFY_FAILED


def _dispatch(cmd_name: str, args: argparse.Namespace, output: Output) -> int | None:
    if cmd_name == "hid":
        return _run_hid(args, output)
    return None


PLUGIN = HarnessPlugin(
    plugin_id="usb-hid",
    version="4.0.0",
    description="Zero-LVGL TinyUSB/BLE HID mouse, wheel, click, and deterministic pulse-train stimulus controller.",
    capabilities=("usb-hid", "ble-hid", "hid"),
    cmake_components=("components/esp-harness-hid",),
    manifest_commands=(
        {
            "name": "hid",
            "summary": "Drive an ESP32 USB-HID / BLE-HID simulator (status/move/scroll/click/burst).",
            "args": ["status | move DX DY | scroll WHEEL [PAN] | click [BTN] | burst --count N --delta D --interval-ms MS"],
            "exit_codes": [0, 1, 2, 10, 11],
            "layer": "plugin",
            "plugin": "usb-hid",
        },
    ),
    register_cli=_register_cli,
    dispatch=_dispatch,
    verifiers={"hid-ready": _verify_hid_ready},
)
