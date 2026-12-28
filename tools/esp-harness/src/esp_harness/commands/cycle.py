"""`esp-harness cycle` — execute the project's configured build/flash/verify/hygiene loop."""
from __future__ import annotations

import argparse
import time
from pathlib import Path

from esp_harness.core.config import load_config
from esp_harness.core.ports import resolve_port
from esp_harness.exit_codes import CYCLE_FAILED, OK, PROJECT_NOT_FOUND
from esp_harness.output import Output


class _SilentOutput(Output):
    """Sub-step sink used in --json mode so child commands never leak text to stdout."""

    def __init__(self, *, verbose: bool = False) -> None:
        super().__init__(json_mode=False, verbose=verbose)
        self.last_error: str | None = None

    def info(self, msg: str) -> None:
        pass

    def warn(self, msg: str) -> None:
        pass

    def debug(self, msg: str) -> None:
        pass

    def success(self, payload, *, human=None) -> None:
        pass

    def failure(self, *, exit_code: int, error: str, details=None, human=None) -> None:
        self.last_error = error


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "cycle",
        help="Run the project's configured agent.cycle loop (build / flash / verify / git-hygiene).",
        description="Execute each step in harness.json agent.cycle sequentially.",
    )
    p.add_argument("--project", type=Path, default=None, help="Project directory (default: walk up for harness.json)")
    p.add_argument("--port", default=None, help="Override serial port (default: hardware.local.json / harness.json / auto)")
    p.add_argument("--size", type=int, default=None, help="Verify capture width (visual-golden only)")
    p.add_argument("--baud", type=int, default=460800, help="Flash baud rate (default: 460800)")
    add_common_flags(p)


def _needs_device_port(steps: list[str], cfg) -> bool:
    if "flash" in steps:
        return True
    if "verify" in steps:
        vtype = str((cfg.verify or {}).get("type", ""))
        if vtype in ("command", "pytest"):
            return False
        return True
    return False


def run(args: argparse.Namespace, output: Output) -> int:
    start_dir = Path(args.project).resolve() if getattr(args, "project", None) else None
    cfg = load_config(start_dir)
    if cfg is None:
        output.failure(exit_code=PROJECT_NOT_FOUND, error="No harness.json found.")
        return PROJECT_NOT_FOUND

    steps = cfg.agent_cycle
    if not steps:
        output.failure(exit_code=CYCLE_FAILED, error="agent.cycle is empty in harness.json")
        return CYCLE_FAILED

    port_override = getattr(args, "port", None)
    resolved_port = port_override
    if _needs_device_port(steps, cfg):
        resolved_port, pcode = resolve_port(
            port_override,
            config_port=cfg.port or None,
            board=cfg.board or None,
            project_dir=cfg.config_path,
            output=output,
        )
        if resolved_port is None:
            return pcode

    size = getattr(args, "size", None) or cfg.screen_size or 480
    baud = getattr(args, "baud", 460800)

    results = []
    for step_name in steps:
        t0 = time.monotonic()
        sub_out: Output = (
            _SilentOutput(verbose=getattr(args, "verbose", False))
            if output.json_mode
            else Output(json_mode=False, verbose=getattr(args, "verbose", False))
        )
        code = _run_step(
            step_name,
            cfg,
            args,
            sub_out=sub_out,
            port=resolved_port,
            size=size,
            baud=baud,
            quiet=output.json_mode,
        )
        elapsed = int((time.monotonic() - t0) * 1000)
        status = "ok" if code == OK else "fail"
        entry: dict[str, object] = {
            "step": step_name,
            "status": status,
            "elapsed_ms": elapsed,
            "exit_code": code,
        }
        if isinstance(sub_out, _SilentOutput) and sub_out.last_error:
            entry["error"] = sub_out.last_error
        results.append(entry)

        if code != OK:
            output.failure(
                exit_code=code,
                error=f"Cycle failed at step '{step_name}'",
                details={"steps": results, "port": resolved_port},
            )
            return code

    output.success(
        {"steps": results, "port": resolved_port, "size": size, "profile": cfg.profile},
        human="Cycle complete: " + " -> ".join(str(s["step"]) for s in results),
    )
    return OK


def _run_step(
    name: str,
    cfg,
    args,
    *,
    sub_out: Output,
    port: str | None,
    size: int,
    baud: int,
    quiet: bool,
) -> int:
    if name == "build":
        from esp_harness.commands import build as cmd_build
        ba = argparse.Namespace(
            project=str(cfg.config_path),
            json=False,
            verbose=getattr(args, "verbose", False),
            quiet=quiet,
        )
        return cmd_build.run(ba, sub_out)

    if name == "flash":
        from esp_harness.commands import flash as cmd_flash
        fa = argparse.Namespace(
            project=str(cfg.config_path),
            port=port,
            baud=baud,
            profile="development",
            allow_dirty_production=False,
            quiet=quiet,
            json=False,
            verbose=getattr(args, "verbose", False),
        )
        return cmd_flash.run(fa, sub_out)

    if name == "verify":
        from esp_harness.commands import verify as cmd_verify
        va = argparse.Namespace(
            project=cfg.config_path,
            verifier=None,
            cmd=None,
            expect=None,
            port=port,
            out=str(cfg.config_path / ".harness" / "latest.png"),
            golden=None,
            update_golden=False,
            no_golden=True,
            tolerance=1.5,
            size=size,
            json=False,
            verbose=getattr(args, "verbose", False),
        )
        return cmd_verify.run(va, sub_out)

    if name == "git-hygiene":
        from esp_harness.commands import git_hygiene as cmd_gh
        ga = argparse.Namespace(
            project=cfg.config_path,
            strict=True,
            production_gate=False,
            roles="default",
            allow_dirty_production=False,
            hook_stop=False,
            hook_session_start=False,
            guard_cmd=None,
            json=False,
            verbose=getattr(args, "verbose", False),
        )
        return cmd_gh.run(ga, sub_out)

    return CYCLE_FAILED
