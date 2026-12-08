"""`esp-harness clean-harness` — enforce a size quota on `<project>/.harness/`."""
from __future__ import annotations

import argparse
from pathlib import Path

from esp_harness.core.config import load_config
from esp_harness.core.hygiene import clean_harness_dir
from esp_harness.exit_codes import OK
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "clean-harness",
        help="Prune old non-preserved files in .harness/ (dry-run by default).",
    )
    p.add_argument("--project", type=Path, default=None, help="Project directory (default: walk up or cwd)")
    p.add_argument("--max-mb", type=float, default=200.0, help="Target quota in MB (default: 200)")
    p.add_argument("--apply", action="store_true", help="Actually delete files (omit for dry-run)")
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    if args.project is not None:
        project = args.project.resolve()
    else:
        cfg = load_config()
        project = cfg.config_path.resolve() if cfg else Path.cwd().resolve()

    res = clean_harness_dir(project, max_mb=args.max_mb, apply=args.apply)
    mode = "deleted" if args.apply else "would delete"
    freed_mb = res["freed_bytes"] / (1024 * 1024)
    total_mb = res["total_bytes"] / (1024 * 1024)
    output.success(
        res,
        human=(
            f".harness/ {total_mb:.1f} MB (quota {args.max_mb:.0f} MB): "
            f"{mode} {res['pruned_count']} file(s), {freed_mb:.1f} MB"
        ),
    )
    return OK
