"""`esp-harness board` — inspect, probe, and scaffold reusable Board Packs."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from esp_harness.core import board_packs, hardware_registry, ports as ports_mod
from esp_harness.core.config import load_config
from esp_harness.exit_codes import CLI_MISUSE, GENERIC_ERROR, OK
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser("board", help="Manage Board Packs (list / show / probe / scaffold).")
    bsub = p.add_subparsers(dest="board_sub", metavar="<action>")
    bsub.required = True

    lst = bsub.add_parser("list", help="List built-in and project-local Board Packs.")
    lst.add_argument("--project", type=Path, default=None)
    add_common_flags(lst)

    shw = bsub.add_parser("show", help="Show verified board specification for one Board Pack.")
    shw.add_argument("board_id")
    shw.add_argument("--project", type=Path, default=None)
    add_common_flags(shw)

    prb = bsub.add_parser("probe", help="Read-only chip MAC / Flash / target probe (zero flash writes).")
    prb.add_argument("--port", default=None)
    prb.add_argument("--before", default="default-reset")
    prb.add_argument("--register", default=None, help="Optionally save probed instance into hardware.local.json under this ID.")
    prb.add_argument("--board-id", default="", help="Board Pack ID when saving with --register.")
    prb.add_argument("--project", type=Path, default=None)
    add_common_flags(prb)

    scf = bsub.add_parser("scaffold", help="Generate a new self-contained Board Pack directory.")
    scf.add_argument("board_id", help="Snake-case board ID (e.g. esp32_s3_devkitc_dual_usb).")
    scf.add_argument("--dir", type=Path, default=None, help="Parent directory (default: <project>/boards or ./boards).")
    scf.add_argument("--name", default="", help="Human-readable board name.")
    scf.add_argument("--target", default="esp32s3")
    scf.add_argument("--flash-mb", type=int, default=8)
    scf.add_argument("--psram-mb", type=int, default=0)
    scf.add_argument("--psram-mode", choices=["quad", "oct"], default="quad")
    scf.add_argument("--docs-url", default="")
    scf.add_argument("--caps", default="", help="Comma-separated capabilities (e.g. usb-hid,ble-hid).")
    scf.add_argument("--dual-usb", action="store_true", help="Configure dedicated UART0 flash/console + native USB-OTG endpoint.")
    scf.add_argument("--from-probe", type=Path, default=None, help="JSON file previously written by `board probe --json`.")
    add_common_flags(scf)

    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    cfg = load_config(getattr(args, "project", None))
    proj_dir = Path(args.project).resolve() if getattr(args, "project", None) else (cfg.config_path if cfg else Path.cwd())
    action = args.board_sub

    if action == "list":
        packs = board_packs.list_board_packs(project_dir=proj_dir)
        items = [bp.to_summary() for bp in packs]
        output.success(
            {"count": len(items), "boards": items},
            human="\n".join(f"  {b['id']:28s} {b['target']:8s} caps={','.join(b['capabilities']) or 'headless'}" for b in items)
            or "No board packs found.",
        )
        return OK

    if action == "show":
        bp = board_packs.get_board_pack(args.board_id, project_dir=proj_dir)
        if bp is None:
            output.failure(exit_code=GENERIC_ERROR, error=f"Board pack not found: {args.board_id}")
            return GENERIC_ERROR
        output.success(bp.to_summary(), human=f"{bp.board_id} ({bp.name}) target={bp.target} flash={bp.flash_size_mb}MB")
        return OK

    if action == "probe":
        port, pcode = ports_mod.resolve_port(args.port, project_dir=proj_dir, output=output)
        if port is None:
            return pcode
        try:
            facts = board_packs.probe_board(port, before=args.before)
        except Exception as exc:
            output.failure(exit_code=GENERIC_ERROR, error=str(exc))
            return GENERIC_ERROR

        if args.register:
            binding = hardware_registry.BoardBinding(
                name=args.register,
                port=port,
                board=args.board_id,
                mac=str(facts.get("mac") or ""),
                flash_size_mb=facts.get("flash_size_mb"),
            )
            reg_path = hardware_registry.save_binding(proj_dir, binding, schema=hardware_registry.SCHEMA_V2)
            facts["registered_as"] = args.register
            facts["registry_path"] = str(reg_path)
        output.success(facts, human=f"Probed {port}: {facts['chip']} MAC={facts['mac']} flash={facts['flash_size_str']}")
        return OK

    if action == "scaffold":
        target_chip = args.target
        flash_mb = args.flash_mb
        if args.from_probe is not None:
            try:
                probed = json.loads(args.from_probe.read_text(encoding="utf-8"))
                target_chip = str(probed.get("target") or target_chip)
                if probed.get("flash_size_mb"):
                    flash_mb = int(probed["flash_size_mb"])
            except Exception as exc:
                output.failure(exit_code=CLI_MISUSE, error=f"Cannot read --from-probe file: {exc}")
                return CLI_MISUSE

        parent = Path(args.dir).resolve() if args.dir else (proj_dir / "boards")
        dest = parent / args.board_id
        caps = [c.strip() for c in args.caps.split(",") if c.strip()]
        try:
            created = board_packs.scaffold_board_pack(
                dest,
                args.board_id,
                name=args.name,
                target=target_chip,
                flash_size_mb=flash_mb,
                psram_mb=args.psram_mb,
                psram_mode=args.psram_mode,
                docs_url=args.docs_url,
                capabilities=caps,
                dual_usb=args.dual_usb,
            )
        except (ValueError, FileExistsError) as exc:
            output.failure(exit_code=GENERIC_ERROR, error=str(exc))
            return GENERIC_ERROR

        output.success(
            {"board_id": args.board_id, "path": str(dest), "files": created},
            human=f"Scaffolded board pack '{args.board_id}' at {dest} ({len(created)} files)",
        )
        return OK

    output.failure(exit_code=CLI_MISUSE, error=f"Unknown board action: {action}")
    return CLI_MISUSE
