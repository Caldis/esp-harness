"""`esp-harness recover` — software USB-Serial-JTAG ROM recovery and chip MAC check."""
from __future__ import annotations

import argparse
from pathlib import Path

from esp_harness.core import ports as ports_mod
from esp_harness.core import usb_recovery
from esp_harness.core.config import load_config
from esp_harness.exit_codes import GENERIC_ERROR, OK
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "recover",
        help="Recover a stuck USB-Serial-JTAG ESP32-S3 into ROM and verify chip MAC (no flash writes).",
    )
    p.add_argument("--port", default=None, help="Serial port (default: hardware.local.json / auto).")
    p.add_argument("--expected-mac", default=None, help="Optional bound chip MAC to verify against.")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--project", type=Path, default=None)
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    cfg = load_config(getattr(args, "project", None))
    port, pcode = ports_mod.resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        project_dir=cfg.config_path if cfg else None,
        output=output,
    )
    if port is None:
        return pcode

    res = usb_recovery.recover_usb_jtag(port, expected_mac=args.expected_mac, baud=args.baud)
    if not res["ok"]:
        output.failure(
            exit_code=GENERIC_ERROR,
            error=str(res.get("error") or f"USB recovery failed at stage {res.get('stage')}"),
            details=res,
        )
        return GENERIC_ERROR
    output.success(res, human=f"Recovered {port} into ROM (MAC={res['observed_mac']})")
    return OK
