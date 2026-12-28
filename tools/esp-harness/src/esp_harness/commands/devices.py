"""`esp-harness devices` — machine-wide device claims, local bindings, and firmware parity."""
from __future__ import annotations

import argparse
from pathlib import Path

from esp_harness.core import device_claim, hardware_registry
from esp_harness.core.config import load_config
from esp_harness.exit_codes import CLAIM_BLOCKED, CLI_MISUSE, OK
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser("devices", help="Manage hardware device claims, local bindings, and firmware parity.")
    dsub = p.add_subparsers(dest="devices_sub", metavar="<action>")
    dsub.required = True

    lst = dsub.add_parser("list", help="List bound devices from hardware.local.json and firmware parity.")
    lst.add_argument("--project", type=Path, default=None)
    add_common_flags(lst)

    clms = dsub.add_parser("claims", help="List active machine-wide device claims.")
    clms.add_argument("--claims-dir", type=Path, default=None)
    clms.add_argument("--all", action="store_true", help="Include expired claims.")
    add_common_flags(clms)

    clm = dsub.add_parser("claim", help="Acquire a standing claim on a device ID.")
    clm.add_argument("device_id")
    clm.add_argument("--holder", required=True)
    clm.add_argument("--reason", required=True)
    clm.add_argument("--ttl", type=int, default=device_claim.DEFAULT_TTL_SECONDS)
    clm.add_argument("--kind", choices=["background", "workbench", "development", "emergency"], default="development")
    clm.add_argument("--method", default="cli")
    clm.add_argument("--preempt", action="store_true")
    clm.add_argument("--claims-dir", type=Path, default=None)
    add_common_flags(clm)

    rel = dsub.add_parser("release", help="Release an active claim on a device ID.")
    rel.add_argument("device_id")
    rel.add_argument("--claim-token", default=None)
    rel.add_argument("--force", action="store_true")
    rel.add_argument("--claims-dir", type=Path, default=None)
    add_common_flags(rel)

    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    action = args.devices_sub

    if action == "list":
        proj = Path(args.project).resolve() if getattr(args, "project", None) else None
        cfg = load_config(proj)
        root = proj or (cfg.config_path if cfg else Path.cwd())
        bindings = hardware_registry.list_bindings(root)
        parity = hardware_registry.compute_firmware_parity(bindings)
        output.success(
            {
                "count": len(bindings),
                "devices": [b.to_dict() for b in bindings],
                "firmware_parity": parity,
            },
            human=f"{len(bindings)} bound device(s); firmware parity={'OK' if parity['consistent'] else 'MISMATCH'}",
        )
        return OK

    if action == "claims":
        cdir = device_claim.claims_dir(override=getattr(args, "claims_dir", None))
        items = device_claim.list_claims(directory=cdir, include_expired=bool(getattr(args, "all", False)))
        output.success(
            {"schema": device_claim.CLAIMS_SCHEMA, "claims_dir": str(cdir), "claims": items},
            human=f"{len(items)} active claim(s) in {cdir}",
        )
        return OK

    if action == "claim":
        try:
            rec = device_claim.claim_device(
                args.device_id,
                holder=args.holder,
                reason=args.reason,
                ttl_seconds=args.ttl,
                kind=args.kind,
                method=args.method,
                directory=getattr(args, "claims_dir", None),
                preempt=bool(args.preempt),
            )
        except device_claim.DeviceClaimConflict as exc:
            output.failure(exit_code=CLAIM_BLOCKED, error=str(exc), details={"active_claim": exc.active_claim})
            return CLAIM_BLOCKED
        except ValueError as exc:
            output.failure(exit_code=CLI_MISUSE, error=str(exc))
            return CLI_MISUSE
        output.success(rec, human=f"Claimed '{args.device_id}' until {rec['expires_at']} (token={rec['token']})")
        return OK

    if action == "release":
        try:
            res = device_claim.release_device(
                args.device_id,
                token=args.claim_token,
                force=bool(args.force),
                directory=getattr(args, "claims_dir", None),
            )
        except device_claim.DeviceClaimConflict as exc:
            output.failure(exit_code=CLAIM_BLOCKED, error=str(exc), details={"active_claim": exc.active_claim})
            return CLAIM_BLOCKED
        output.success(res, human=f"Released '{args.device_id}' (released={res['released']})")
        return OK

    output.failure(exit_code=CLI_MISUSE, error=f"Unknown devices action: {action}")
    return CLI_MISUSE
