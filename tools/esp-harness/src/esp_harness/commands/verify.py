"""`esp-harness verify` — pluggable verification dispatcher (headless & display).

Dispatches to the verifier configured in `harness.json` `verify.type` (or `--verifier`):
  - `command` / `pytest`: run a host-in-the-loop verification command (e.g. pytest
    for `esp32-mos-mouse-test`) with structured stdout/stderr & exit code capture.
  - `console-assert`: send a firmware console command and assert expected regex/JSON.
  - `visual-golden`: registered by the `display-lvgl` plugin (screenshot + golden diff).
  - Any verifier registered by an installed or project-local capability plugin
    (e.g. `hid-ready` from `usb-hid`).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

from esp_harness.core import plugins as plugins_mod
from esp_harness.core.config import HarnessConfig, load_config
from esp_harness.core.console_session import ConsoleSession
from esp_harness.core.ports import resolve_port
from esp_harness.exit_codes import OK, VERIFY_FAILED
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "verify",
        help="Run the project's configured verifier (command, console-assert, visual-golden, or plugin verifier).",
        description="Execute pluggable verification declared in harness.json or overridden via --verifier.",
    )
    p.add_argument("--project", type=Path, default=None, help="Project directory (default: walk up for harness.json).")
    p.add_argument("--verifier", default=None, help="Override verifier name (command | console-assert | visual-golden | plugin verifier).")
    p.add_argument("--cmd", default=None, help="Override shell command when using verifier=command or console command for console-assert.")
    p.add_argument("--expect", default=None, help="Expected regex for verifier=console-assert.")
    p.add_argument("--port", default=None, help="Serial port (default: from hardware.local.json / harness.json)")
    p.add_argument("--out", default=None, help="Screenshot output path (visual-golden only; default .harness/latest.png)")
    p.add_argument("--golden", default=None, help="Golden image path (visual-golden only)")
    p.add_argument("--no-golden", action="store_true", help="Capture only, skip golden diff (visual-golden only)")
    p.add_argument("--update-golden", action="store_true", help="Overwrite golden with capture (visual-golden only)")
    p.add_argument("--tolerance", type=float, default=1.5, help="Max mean abs per-channel diff (visual-golden only)")
    p.add_argument("--size", type=int, default=None, help="Capture size (visual-golden only)")
    add_common_flags(p)


def _run_command_verifier(args: argparse.Namespace, cfg: HarnessConfig | None, output: Output) -> int:
    spec = cfg.verify if cfg and isinstance(cfg.verify, dict) else {}
    cwd = cfg.config_path if cfg else Path.cwd()
    raw_cmd = getattr(args, "cmd", None) or spec.get("cmd")
    if not raw_cmd:
        output.failure(exit_code=VERIFY_FAILED, error="No command configured in harness.json verify.cmd or --cmd")
        return VERIFY_FAILED

    if isinstance(raw_cmd, str):
        cmd_list = raw_cmd.split()
    else:
        cmd_list = [str(x) for x in raw_cmd]

    # Resolve bare `pytest` against the current interpreter so it always works inside venvs.
    if cmd_list and cmd_list[0] == "pytest":
        cmd_list = [sys.executable, "-m", "pytest", *cmd_list[1:]]

    started = time.monotonic()
    proc = subprocess.run(
        cmd_list,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=float(spec.get("timeout", 120.0)),
        check=False,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    details = {
        "verifier": "command",
        "cmd": cmd_list,
        "cwd": str(cwd),
        "returncode": proc.returncode,
        "elapsed_ms": elapsed_ms,
        "stdout_tail": proc.stdout.splitlines()[-25:],
        "stderr_tail": proc.stderr.splitlines()[-25:],
    }
    if proc.returncode != 0:
        output.failure(
            exit_code=VERIFY_FAILED,
            error=f"Command verifier failed (exit {proc.returncode}): {' '.join(cmd_list)}",
            details=details,
        )
        return VERIFY_FAILED
    output.success({**details, "status": "pass"}, human=f"Verified command OK in {elapsed_ms} ms: {' '.join(cmd_list)}")
    return OK


def _run_console_assert_verifier(args: argparse.Namespace, cfg: HarnessConfig | None, output: Output) -> int:
    spec = cfg.verify if cfg and isinstance(cfg.verify, dict) else {}
    console_cmd = getattr(args, "cmd", None) or spec.get("cmd") or "?ping"
    expect_re = getattr(args, "expect", None) or spec.get("expect") or "pong"

    port, pcode = resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        project_dir=cfg.config_path if cfg else None,
        output=output,
    )
    if not port:
        return pcode

    try:
        with ConsoleSession(port, baud=115200) as session:
            resp = session.send(str(console_cmd), timeout=float(spec.get("timeout", 5.0)))
    except Exception as exc:
        output.failure(exit_code=VERIFY_FAILED, error=f"console-assert serial error: {exc}")
        return VERIFY_FAILED

    if not resp.ok or not re.search(str(expect_re), resp.text):
        output.failure(
            exit_code=VERIFY_FAILED,
            error=f"console-assert failed for `{console_cmd}` (expected /{expect_re}/, got {resp.text!r})",
            details={"port": port, "cmd": console_cmd, "expect": expect_re, "ok": resp.ok, "reply": resp.text},
        )
        return VERIFY_FAILED

    output.success(
        {"status": "pass", "verifier": "console-assert", "port": port, "cmd": console_cmd, "reply": resp.text},
        human=f"Verified console `{console_cmd}` -> {resp.text}",
    )
    return OK


def run(args: argparse.Namespace, output: Output) -> int:
    proj = Path(args.project).resolve() if getattr(args, "project", None) else None
    cfg = load_config(proj)

    verifier_name = getattr(args, "verifier", None)
    if not verifier_name:
        if cfg and isinstance(cfg.verify, dict) and cfg.verify.get("type"):
            verifier_name = str(cfg.verify["type"])
        elif cfg and cfg.is_headless():
            verifier_name = "console-assert"
        else:
            verifier_name = "visual-golden"

    if verifier_name in ("command", "pytest"):
        return _run_command_verifier(args, cfg, output)
    if verifier_name == "console-assert":
        return _run_console_assert_verifier(args, cfg, output)

    plugin_verifier = plugins_mod.get_verifier(verifier_name, cfg)
    if plugin_verifier is not None:
        return plugin_verifier(args, cfg, output)

    output.failure(exit_code=VERIFY_FAILED, error=f"Unknown verifier '{verifier_name}'")
    return VERIFY_FAILED


def run_visual_golden(args: argparse.Namespace, cfg: HarnessConfig | None, output: Output) -> int:
    """Display-LVGL screenshot + golden diff verifier (invoked by `display-lvgl` plugin)."""
    port, pcode = resolve_port(
        getattr(args, "port", None),
        config_port=cfg.port if cfg and cfg.port else None,
        board=cfg.board if cfg and cfg.board else None,
        project_dir=cfg.config_path if cfg else None,
        output=output,
    )
    if not port:
        return pcode

    size = getattr(args, "size", None) or (cfg.screen_size if cfg else 480) or 480
    out_path = getattr(args, "out", None) or ".harness/latest.png"
    out_full = Path(out_path)
    out_full.parent.mkdir(parents=True, exist_ok=True)

    from esp_harness.commands import screenshot as cmd_screenshot
    from esp_harness.commands.cycle import _SilentOutput

    fake_args = argparse.Namespace(
        port=port,
        out=out_full,
        size=size,
        baud=115200,
        timeout=None,
        json=False,
        verbose=getattr(args, "verbose", False),
    )
    fake_output: Output = (
        _SilentOutput(verbose=False) if output.json_mode else Output(json_mode=False, verbose=False)
    )
    code = cmd_screenshot.run(fake_args, fake_output)

    if code != OK:
        output.failure(
            exit_code=VERIFY_FAILED,
            error="Screenshot capture failed",
            details={"screenshot_exit_code": code},
        )
        return VERIFY_FAILED

    if getattr(args, "no_golden", False):
        output.success(
            {"screenshot": str(out_full), "status": "captured"},
            human=f"Captured {out_full} (no golden diff requested)",
        )
        return OK

    return _diff_against_golden(args, cfg, port, out_full, output)


def _current_scene(port: str) -> str:
    try:
        import json as _json
        with ConsoleSession(port, baud=115200) as session:
            resp = session.send("?stat", timeout=3.0)
        raw = getattr(resp, "payload", None) or getattr(resp, "text", None) or ""
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        start = raw.find("{")
        if start >= 0:
            sid = _json.loads(raw[start:]).get("scene_id")
            if isinstance(sid, str) and sid.strip():
                return "".join(c if c.isalnum() or c in "-_" else "_" for c in sid)
    except Exception:
        pass
    return "screen"


def _diff_against_golden(args, cfg, port: str, shot: Path, output: Output) -> int:
    try:
        from PIL import Image, ImageChops  # type: ignore[import-untyped]
    except ImportError:
        output.failure(
            exit_code=VERIFY_FAILED,
            error="Pillow is required for visual-golden diffing (pip install 'esp-harness[display]')",
        )
        return VERIFY_FAILED

    scene = _current_scene(port)
    golden = (
        Path(args.golden)
        if getattr(args, "golden", None)
        else Path(".harness/golden") / f"{scene}.png"
    )

    if getattr(args, "update_golden", False) or not golden.exists():
        golden.parent.mkdir(parents=True, exist_ok=True)
        Image.open(shot).save(golden)
        reason = "updated" if getattr(args, "update_golden", False) else "created"
        output.success(
            {
                "screenshot": str(shot),
                "golden": str(golden),
                "scene": scene,
                "status": "baseline",
                "reason": reason,
            },
            human=f"Golden {reason} for scene '{scene}': {golden} (no diff performed this run)",
        )
        return OK

    a = Image.open(golden).convert("RGB")
    b = Image.open(shot).convert("RGB")
    if a.size != b.size:
        output.failure(
            exit_code=VERIFY_FAILED,
            error=f"Size mismatch: golden {a.size} vs capture {b.size}",
            details={"golden": str(golden), "screenshot": str(shot), "scene": scene},
        )
        return VERIFY_FAILED

    diff = ImageChops.difference(a, b)
    hist = diff.histogram()
    total = a.size[0] * a.size[1] * 3
    abs_sum = sum(i % 256 * n for i, n in enumerate(hist))
    mean_abs = abs_sum / total if total else 0.0
    worst = max((i % 256) for i, n in enumerate(hist) if n) if any(hist) else 0
    changed = sum(n for i, n in enumerate(hist) if (i % 256) > 8)
    changed_pct = 100.0 * changed / total if total else 0.0

    tol = getattr(args, "tolerance", 1.5)
    details = {
        "screenshot": str(shot),
        "golden": str(golden),
        "scene": scene,
        "mean_abs_diff": round(mean_abs, 3),
        "max_channel_diff": worst,
        "changed_pct": round(changed_pct, 3),
        "tolerance": tol,
    }
    if mean_abs > tol:
        dp = shot.with_name(shot.stem + "-diff.png")
        diff.save(dp)
        details["diff_image"] = str(dp)
        output.failure(
            exit_code=VERIFY_FAILED,
            error=f"Visual regression on scene '{scene}': mean abs diff {mean_abs:.2f} > tolerance {tol}",
            details=details,
        )
        return VERIFY_FAILED

    output.success(
        {**details, "status": "pass"},
        human=f"Verified '{scene}' against {golden.name}: mean diff {mean_abs:.2f} <= {tol}",
    )
    return OK
