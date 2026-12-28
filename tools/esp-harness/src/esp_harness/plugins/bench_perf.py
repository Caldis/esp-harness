"""Capability plugin: `bench-perf` (device perf snapshot + condition-checked regression ledger)."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from esp_harness.core.perf_ledger import PerfLedgerError, compare_against_baseline, load_json_file
from esp_harness.core.plugins import HarnessPlugin
from esp_harness.exit_codes import CLI_MISUSE, GIT_HYGIENE_BLOCKED, OK, REGRESSION_FAILED
from esp_harness.output import Output


def _register_cli(sub: Any, add_common_flags: Any) -> None:
    from esp_harness.commands import bench as cmd_bench
    cmd_bench.add_subparser(sub, add_common_flags)

    p = sub.add_parser(
        "perf-compare",
        help="Compare a measurement JSON against a condition-verified baseline ledger.",
    )
    p.add_argument("result", type=Path, help="Measurement JSON result file.")
    p.add_argument("--baseline", type=Path, required=True, help="Baseline ledger JSON file.")
    p.add_argument("--condition", default=None, help="Named condition (auto-detected if omitted).")
    add_common_flags(p)


def _run_perf_compare(args: argparse.Namespace, output: Output) -> int:
    try:
        result = load_json_file(args.result)
        baseline = load_json_file(args.baseline)
        rc, report = compare_against_baseline(result, baseline, condition=args.condition)
    except PerfLedgerError as exc:
        output.failure(exit_code=CLI_MISUSE, error=str(exc))
        return CLI_MISUSE

    if rc == 0:
        output.success(report, human=f"perf-compare PASSED ({report.get('condition')})")
        return OK
    if rc == 3:
        output.failure(
            exit_code=GIT_HYGIENE_BLOCKED,
            error=report.get("reason") or "Condition mismatch or missing metrics",
            details=report,
        )
        return GIT_HYGIENE_BLOCKED
    output.failure(
        exit_code=REGRESSION_FAILED,
        error=f"Performance regression detected ({len(report.get('regressions', []))} metric(s))",
        details=report,
    )
    return REGRESSION_FAILED


def _dispatch(cmd_name: str, args: argparse.Namespace, output: Output) -> int | None:
    if cmd_name == "bench":
        from esp_harness.commands import bench as cmd_bench
        return cmd_bench.run(args, output)
    if cmd_name == "perf-compare":
        return _run_perf_compare(args, output)
    return None


PLUGIN = HarnessPlugin(
    plugin_id="bench-perf",
    version="4.0.0",
    description="Standardised performance snapshots and condition-checked regression ledger.",
    capabilities=("bench-perf", "bench"),
    manifest_commands=(
        {
            "name": "bench",
            "summary": "Standardised performance snapshot with per-project baseline diff.",
            "args": ["[--quick]", "[--out PATH.json]", "[--baseline]", "[--compare]"],
            "exit_codes": [0, 1, 10, 11],
            "layer": "plugin",
            "plugin": "bench-perf",
        },
        {
            "name": "perf-compare",
            "summary": "Condition-checked regression comparison refusing cross-condition mixing.",
            "args": ["<result.json>", "--baseline BASELINE.json", "[--condition NAME]"],
            "exit_codes": [0, 2, 3, 4],
            "layer": "plugin",
            "plugin": "bench-perf",
        },
    ),
    register_cli=_register_cli,
    dispatch=_dispatch,
)
