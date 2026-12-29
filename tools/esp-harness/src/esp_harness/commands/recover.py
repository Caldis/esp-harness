"""`esp-harness recover` — software USB-Serial-JTAG ROM recovery and chip MAC check."""
from __future__ import annotations

import argparse
from pathlib import Path

from esp_harness.core import board_lock, board_packs, device_claim, usb_recovery
from esp_harness.core import ports as ports_mod
from esp_harness.core.config import load_config
from esp_harness.exit_codes import CLAIM_BLOCKED, DEVICE_BUSY, GENERIC_ERROR, OK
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
    p.add_argument("--claim-token", default=None, help="Claim token when target device holds an active standing claim.")
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    cfg = load_config(getattr(args, "project", None))
    if cfg and cfg.board:
        bp = board_packs.get_board_pack(cfg.board, project_dir=cfg.config_path)
        flash_ep = bp.endpoints.get("flash", {}) if bp and isinstance(bp.endpoints, dict) else {}
        if isinstance(flash_ep, dict) and flash_ep.get("transport") == "usb_uart":
            output.info(
                f"note: board '{cfg.board}' flashes over UART0 bridge (usb_uart), not USB-Serial-JTAG; "
                "standard `esp-harness flash` auto-resets via DTR/RTS."
            )

    port, pcode = ports_mod.resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        endpoint="flash",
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
            what="recover device into ROM",
        )
    except device_claim.DeviceClaimConflict as exc:
        output.failure(exit_code=CLAIM_BLOCKED, error=str(exc), details={"active_claim": exc.active_claim})
        return CLAIM_BLOCKED

    try:
        with board_lock.board_lock(port, purpose="recover", root=cfg.config_path if cfg else None):
            res = usb_recovery.recover_usb_jtag(port, expected_mac=args.expected_mac, baud=args.baud)
    except (board_lock.BoardBusy, board_lock.BoardReserved) as exc:
        output.failure(exit_code=DEVICE_BUSY, error=str(exc), details={"port": port})
        return DEVICE_BUSY

    if not res["ok"]:
        output.failure(
            exit_code=GENERIC_ERROR,
            error=str(res.get("error") or f"USB recovery failed at stage {res.get('stage')}"),
            details=res,
        )
        return GENERIC_ERROR
    output.success(res, human=f"Recovered {port} into ROM (MAC={res['observed_mac']})")
    return OK
