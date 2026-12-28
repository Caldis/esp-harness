"""`esp-harness plugin` — discover, enable/disable, and scaffold capability plugins."""
from __future__ import annotations

import argparse
from pathlib import Path

from esp_harness.core import plugins as plugins_mod
from esp_harness.core.config import load_config
from esp_harness.exit_codes import CLI_MISUSE, GENERIC_ERROR, OK, PROJECT_NOT_FOUND
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser("plugin", help="Manage hardware capability plugins (list / enable / disable / scaffold).")
    psub = p.add_subparsers(dest="plugin_sub", metavar="<action>")
    psub.required = True

    lst = psub.add_parser("list", help="List built-in, entry-point, and project-local plugins.")
    lst.add_argument("--project", type=Path, default=None)
    add_common_flags(lst)

    en = psub.add_parser("enable", help="Enable a capability plugin in harness.json.")
    en.add_argument("plugin_id")
    en.add_argument("--project", type=Path, default=None)
    add_common_flags(en)

    dis = psub.add_parser("disable", help="Disable a capability plugin in harness.json.")
    dis.add_argument("plugin_id")
    dis.add_argument("--project", type=Path, default=None)
    add_common_flags(dis)

    scf = psub.add_parser("scaffold", help="Generate a local capability plugin skeleton (Python + C + pytest).")
    scf.add_argument("plugin_id")
    scf.add_argument("--dir", type=Path, default=None, help="Parent directory (default: <project>/plugins or ./plugins).")
    scf.add_argument("--description", default="")
    scf.add_argument("--register", action="store_true", help="Automatically add the scaffolded plugin path to harness.json.")
    scf.add_argument("--project", type=Path, default=None)
    add_common_flags(scf)

    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    proj_hint = Path(args.project).resolve() if getattr(args, "project", None) else None
    cfg = load_config(proj_hint)
    action = args.plugin_sub

    if action == "list":
        all_plugins = plugins_mod.discover_plugins(cfg)
        items = [p.summary(active=plugins_mod.is_plugin_active(p, cfg)) for p in all_plugins]
        output.success(
            {"count": len(items), "plugins": items},
            human="\n".join(
                f"  [{'ON ' if i['active'] else 'off'}] {i['id']:16s} ({i['source']}) cmds={','.join(i['commands']) or '-'}"
                for i in items
            ),
        )
        return OK

    if action in ("enable", "disable"):
        if cfg is None:
            output.failure(exit_code=PROJECT_NOT_FOUND, error="No harness.json found.")
            return PROJECT_NOT_FOUND
        pid = args.plugin_id
        plugin = plugins_mod.get_plugin(pid, cfg)
        canonical = plugin.plugin_id if plugin else pid
        caps = list(cfg.capabilities)
        if action == "enable":
            if canonical not in caps:
                caps.append(canonical)
            cfg.capabilities = caps
            cfg.save()
            output.success({"plugin": canonical, "enabled": True, "capabilities": cfg.capabilities},
                           human=f"Enabled plugin '{canonical}' in {cfg.config_path / 'harness.json'}")
            return OK
        cfg.capabilities = [c for c in caps if c != canonical and c != pid]
        cfg.save()
        output.success({"plugin": canonical, "enabled": False, "capabilities": cfg.capabilities},
                       human=f"Disabled plugin '{canonical}' in {cfg.config_path / 'harness.json'}")
        return OK

    if action == "scaffold":
        base = Path(args.dir).resolve() if args.dir else ((cfg.config_path if cfg else Path.cwd()) / "plugins")
        dest = base / args.plugin_id
        try:
            created = plugins_mod.scaffold_plugin(dest, args.plugin_id, description=args.description)
        except (ValueError, FileExistsError) as exc:
            output.failure(exit_code=GENERIC_ERROR, error=str(exc))
            return GENERIC_ERROR

        registered = False
        if args.register and cfg is not None:
            try:
                rel = dest.relative_to(cfg.config_path).as_posix()
            except ValueError:
                rel = str(dest)
            if rel not in cfg.plugins:
                cfg.plugins.append(rel)
            if args.plugin_id not in cfg.capabilities:
                cfg.capabilities.append(args.plugin_id)
            cfg.save()
            registered = True

        output.success(
            {"plugin_id": args.plugin_id, "path": str(dest), "files": created, "registered": registered},
            human=f"Scaffolded plugin '{args.plugin_id}' at {dest} ({len(created)} files)",
        )
        return OK

    output.failure(exit_code=CLI_MISUSE, error=f"Unknown plugin action: {action}")
    return CLI_MISUSE
