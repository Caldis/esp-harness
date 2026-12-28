"""`esp-harness git-hygiene` — config-driven Git hygiene, production gate, and agent hooks."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from esp_harness.core import git_hygiene
from esp_harness.core.config import load_config
from esp_harness.exit_codes import GIT_HYGIENE_BLOCKED, OK
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "git-hygiene",
        help="Inspect uncommitted/unpushed git state, enforce production flash gates, or emit agent hook JSON.",
    )
    p.add_argument("--project", type=Path, default=None, help="Repository root (default: harness.json or cwd).")
    p.add_argument("--strict", action="store_true", help="Exit 3 when hygiene level is warn or critical.")
    p.add_argument("--production-gate", action="store_true", help="Enforce production delivery gate (exit 3 on block).")
    p.add_argument("--roles", default="default", help="Comma-separated firmware roles for --production-gate.")
    p.add_argument("--allow-dirty-production", action="store_true", help="Explicit local override for --production-gate.")
    p.add_argument("--hook-stop", action="store_true", help="Emit Claude Code / Codex Stop hook JSON.")
    p.add_argument("--hook-session-start", action="store_true", help="Emit Claude Code / Codex SessionStart hook JSON.")
    p.add_argument("--guard-cmd", default=None, help="Check a shell command against destructive-git / .harness rules.")
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    if args.guard_cmd is not None:
        ok, rule_id, message = git_hygiene.check_shell_command_safety(args.guard_cmd)
        if not ok:
            output.failure(exit_code=GIT_HYGIENE_BLOCKED, error=message or "Blocked", details={"rule": rule_id})
            return GIT_HYGIENE_BLOCKED
        output.success({"allowed": True, "command": args.guard_cmd}, human="Command allowed")
        return OK

    proj_hint = Path(args.project).resolve() if getattr(args, "project", None) else None
    cfg = load_config(proj_hint)
    root = proj_hint or (cfg.config_path if cfg else Path.cwd())
    role_inputs = cfg.role_input_paths() if cfg else None

    if args.hook_stop:
        print(json.dumps(git_hygiene.hook_stop_output(root, role_inputs=role_inputs), ensure_ascii=False))
        return OK
    if args.hook_session_start:
        print(json.dumps(git_hygiene.hook_session_start_output(root, role_inputs=role_inputs), ensure_ascii=False))
        return OK

    if args.production_gate:
        roles = [r.strip() for r in args.roles.split(",") if r.strip()] or ["default"]
        gate = git_hygiene.check_production_gate(
            root,
            roles,
            role_inputs=role_inputs or None,
            allow_dirty=bool(args.allow_dirty_production),
        )
        if not gate["ok"]:
            output.failure(
                exit_code=GIT_HYGIENE_BLOCKED,
                error="; ".join(gate.get("blockers", [])) or "Production delivery blocked by git hygiene",
                details=gate,
            )
            return GIT_HYGIENE_BLOCKED
        output.success(gate, human=f"production gate {gate['status']} (roles={','.join(roles)})")
        return OK

    info = git_hygiene.inspect_git_hygiene(root, role_inputs=role_inputs or None)
    if args.strict and info.get("level") in ("warn", "critical"):
        output.failure(
            exit_code=GIT_HYGIENE_BLOCKED,
            error=info.get("banner") or "Git hygiene alert",
            details=info,
        )
        return GIT_HYGIENE_BLOCKED
    output.success(info, human=info.get("banner") or f"git hygiene OK (head={info.get('head_prefix')})")
    return OK
