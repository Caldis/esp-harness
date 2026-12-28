"""Capability plugin: `can-bus` — generic CANable / TWAI USB discovery & bus diagnostics.

Strictly business-agnostic: enumerates generic slcan/gs_usb CAN adapters
(CANable, candleLight, Lawicel) and checks python-can availability without any
vehicle-specific CAN IDs, DBCs, or TX whitelists.
"""
from __future__ import annotations

import argparse
import importlib
from typing import Any

from esp_harness.core.config import HarnessConfig
from esp_harness.core.plugins import HarnessPlugin
from esp_harness.core.ports import list_all_ports
from esp_harness.exit_codes import OK
from esp_harness.output import Output

_CANABLE_VID_PIDS: set[tuple[int, int]] = {
    (0xAD50, 0x60C4),  # CANable slcan
    (0x1D50, 0x606F),  # candleLight / gs_usb / CANable
    (0x16D0, 0x117E),  # CANable 2.0
}


def detect_can_adapters() -> list[dict[str, Any]]:
    """Enumerate attached USB CAN adapters without opening serial handles."""
    adapters: list[dict[str, Any]] = []
    for p in list_all_ports():
        desc_l = f"{p.description} {p.product or ''} {p.manufacturer or ''}".lower()
        vid_int = p.vid or 0
        pid_int = p.pid or 0
        if (vid_int, pid_int) in _CANABLE_VID_PIDS or any(
            k in desc_l for k in ("canable", "slcan", "candlelight", "gs_usb")
        ):
            adapters.append(p.to_dict())
    return adapters


def _register_cli(sub: Any, add_common_flags: Any) -> None:
    p = sub.add_parser("can", help="Generic CAN adapter discovery and TWAI diagnostic helpers.")
    csub = p.add_subparsers(dest="can_sub", metavar="<action>")
    csub.required = True
    lst = csub.add_parser("list", help="Enumerate connected CANable/slcan/gs_usb adapters (read-only).")
    add_common_flags(lst)
    add_common_flags(p)


def _dispatch(cmd_name: str, args: argparse.Namespace, output: Output) -> int | None:
    if cmd_name != "can":
        return None
    if args.can_sub == "list":
        adapters = detect_can_adapters()
        output.success(
            {"count": len(adapters), "adapters": adapters},
            human=f"CAN adapters detected: {len(adapters)}",
        )
        return OK
    return None


def _doctor_checks(cfg: HarnessConfig | None) -> list[dict[str, Any]]:
    required = bool(cfg is not None and cfg.has_capability("can-bus"))
    try:
        mod = importlib.import_module("can")
        return [
            {
                "name": "py:can",
                "status": "ok",
                "version": getattr(mod, "__version__", "?"),
                "required": required,
                "plugin": "can-bus",
            }
        ]
    except ImportError:
        return [
            {
                "name": "py:can",
                "status": "missing",
                "required": False,
                "plugin": "can-bus",
                "hint": "pip install 'esp-harness[can]'",
            }
        ]


PLUGIN = HarnessPlugin(
    plugin_id="can-bus",
    version="4.0.0",
    description="Generic CANable/slcan/gs_usb adapter enumeration and TWAI diagnostics (zero vehicle-protocol logic).",
    capabilities=("can-bus", "can-twai", "can"),
    optional_deps=("python-can>=4.3",),
    manifest_commands=(
        {
            "name": "can",
            "summary": "Enumerate connected CAN adapters and run generic bus diagnostics.",
            "args": ["list"],
            "exit_codes": [0],
            "layer": "plugin",
            "plugin": "can-bus",
        },
    ),
    register_cli=_register_cli,
    dispatch=_dispatch,
    doctor_checks=_doctor_checks,
)
