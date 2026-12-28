"""`esp-harness upgrade` — inspect and migrate consumer projects across esp-harness schema versions.

Makes cross-repo upgrades painless and agent-automatable:
  - `--check`: read-only audit of `harness.json` schema, `harness.min_version`,
    legacy `ESP_HARNESS_TOOLKIT` references, and deprecated module keys.
  - `--dry-run`: preview exact `harness.json` v2 migration diff without writing.
  - `--apply`: rewrite `harness.json` to v2 schema in place (preserving all
    existing project settings and comments-free structured JSON).
"""
from __future__ import annotations

import argparse
import difflib
import json
from pathlib import Path
from typing import Any

from esp_harness import __version__
from esp_harness.core.config import (
    CONFIG_FILENAME,
    PLUGIN_API_VERSION,
    SCHEMA_V2,
    load_config,
    version_satisfies,
)
from esp_harness.exit_codes import OK, PROJECT_NOT_FOUND, UPGRADE_REQUIRED
from esp_harness.output import Output


def _scan_legacy_refs(project_dir: Path) -> list[str]:
    hits: list[str] = []
    for rel in ("tools/agent.py", "CMakeLists.txt", "web/packages/mock-server/src/agent-adapter.mjs"):
        p = project_dir / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "esp32-harness-toolkit" in text or "ESP_HARNESS_TOOLKIT" in text:
            hits.append(rel)
    return hits


def plan_upgrade(project_dir: Path, *, target_version: str = __version__) -> dict[str, Any]:
    """Compute non-destructive upgrade plan for `project_dir`."""
    cfg = load_config(project_dir)
    if cfg is None:
        return {"found": False, "error": f"No {CONFIG_FILENAME} found in or above {project_dir}"}

    cfg_file = cfg.config_path / CONFIG_FILENAME
    before_text = cfg_file.read_text(encoding="utf-8")

    findings: list[dict[str, str]] = []
    if cfg.is_legacy_v1:
        findings.append(
            {
                "kind": "schema_upgrade",
                "message": f"harness.json lacks v2 schema ({SCHEMA_V2}); will migrate to explicit capabilities & verify spec",
            }
        )
    if not cfg.harness_min_version:
        findings.append(
            {
                "kind": "pin_missing",
                "message": f"harness.min_version not pinned; will set to {target_version}",
            }
        )
    elif not version_satisfies(__version__, cfg.harness_min_version):
        findings.append(
            {
                "kind": "toolkit_too_old",
                "message": f"Installed esp-harness {__version__} < required min_version {cfg.harness_min_version}",
            }
        )

    legacy_refs = _scan_legacy_refs(cfg.config_path)
    for rel in legacy_refs:
        findings.append(
            {
                "kind": "legacy_toolkit_ref",
                "message": f"{rel} still references archived esp32-harness-toolkit / ESP_HARNESS_TOOLKIT",
            }
        )

    # Build migrated v2 payload via cfg.to_dict() so key ordering is 100% idempotent in one pass.
    cfg.schema = SCHEMA_V2
    cfg.harness_min_version = target_version
    cfg.plugin_api = PLUGIN_API_VERSION
    if not cfg.capabilities:
        cfg.capabilities = cfg.effective_capabilities()
    if not cfg.verify:
        cfg.verify = {"type": "visual-golden"} if not cfg.is_headless() else {"type": "command", "cmd": ["pytest", "-q"]}
    upgraded = cfg.to_dict()

    after_text = json.dumps(upgraded, indent=2, ensure_ascii=False) + "\n"
    diff_lines = list(
        difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f"{CONFIG_FILENAME} (before)",
            tofile=f"{CONFIG_FILENAME} (after)",
        )
    )
    return {
        "found": True,
        "project_dir": str(cfg.config_path),
        "config_file": str(cfg_file),
        "installed_version": __version__,
        "target_version": target_version,
        "needs_upgrade": bool(findings or diff_lines),
        "findings": findings,
        "legacy_refs": legacy_refs,
        "diff": "".join(diff_lines),
        "after_text": after_text,
    }


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "upgrade",
        help="Check or migrate a consumer project's harness.json and check version compatibility.",
    )
    p.add_argument("--project", type=Path, default=None, help="Project directory (default: walk up for harness.json).")
    p.add_argument("--to", dest="target_version", default=__version__, help="Target esp-harness min_version pin.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read-only check; exit 60 if migration is recommended.")
    mode.add_argument("--dry-run", action="store_true", help="Print unified diff without modifying files.")
    mode.add_argument("--apply", action="store_true", help="Apply harness.json migration in place.")
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    proj = Path(args.project).resolve() if getattr(args, "project", None) else Path.cwd()
    plan = plan_upgrade(proj, target_version=args.target_version)
    if not plan["found"]:
        output.failure(exit_code=PROJECT_NOT_FOUND, error=str(plan["error"]))
        return PROJECT_NOT_FOUND

    payload = {k: v for k, v in plan.items() if k != "after_text"}

    if args.apply:
        if plan["diff"]:
            Path(plan["config_file"]).write_text(plan["after_text"], encoding="utf-8")
            payload["applied"] = True
        else:
            payload["applied"] = False
        output.success(
            payload,
            human=f"Upgraded {plan['config_file']} to {SCHEMA_V2} (min_version={args.target_version})"
            if payload["applied"]
            else f"{plan['config_file']} is already up to date.",
        )
        return OK

    if args.check and plan["needs_upgrade"]:
        output.failure(
            exit_code=UPGRADE_REQUIRED,
            error=f"Project requires upgrade ({len(plan['findings'])} finding(s)); run `esp-harness upgrade --apply`",
            details=payload,
        )
        return UPGRADE_REQUIRED

    human = plan["diff"] if args.dry_run and plan["diff"] else (
        f"Upgrade plan: {len(plan['findings'])} finding(s) (needs_upgrade={plan['needs_upgrade']})"
    )
    output.success(payload, human=human)
    return OK
