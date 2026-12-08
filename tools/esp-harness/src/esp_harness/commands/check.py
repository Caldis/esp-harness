"""`esp-harness check` — repository quality checks (cross-platform, agent docs, clang-tidy)."""
from __future__ import annotations

import argparse
from pathlib import Path

from esp_harness.core.config import load_config
from esp_harness.core.hygiene import check_agent_docs, check_cross_platform, run_clang_tidy
from esp_harness.exit_codes import GENERIC_ERROR, OK
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "check",
        help="Run cross-platform, agent-doc, and optional clang-tidy checks.",
    )
    p.add_argument("--project", type=Path, default=None, help="Project directory (default: walk up or cwd)")
    p.add_argument("--clang-tidy", action="store_true", help="Also run clang-tidy if compile_commands.json exists")
    p.add_argument("--max-doc-kb", type=int, default=16, help="AGENTS.md/CLAUDE.md size budget in KB (default: 16)")
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    if args.project is not None:
        project = args.project.resolve()
    else:
        cfg = load_config()
        project = cfg.config_path.resolve() if cfg else Path.cwd().resolve()

    xp = check_cross_platform(project)
    docs = check_agent_docs(project, max_bytes=args.max_doc_kb * 1024)
    findings = [f.to_dict() for f in (xp + docs)]

    tidy_res = None
    tidy_failed = False
    if args.clang_tidy:
        tidy_res = run_clang_tidy(project)
        if tidy_res.get("available") and tidy_res.get("returncode", 0) != 0:
            tidy_failed = True

    payload = {
        "project": str(project),
        "finding_count": len(findings),
        "findings": findings,
        "clang_tidy": tidy_res,
    }
    if findings or tidy_failed:
        lines = [
            f"  [{f['category']}] {f['path']}" + (f":{f['line']}" if f["line"] else "") + f" — {f['message']}"
            for f in findings[:25]
        ]
        output.failure(
            exit_code=GENERIC_ERROR,
            error=f"{len(findings)} check finding(s)" + (" + clang-tidy errors" if tidy_failed else ""),
            details=payload,
            human="\n".join(lines) if lines else None,
        )
        return GENERIC_ERROR

    output.success(payload, human=f"check OK ({project.name}: 0 findings)")
    return OK
