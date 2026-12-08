"""`esp-harness verify` — screenshot + structured pass/fail output."""
from __future__ import annotations

import argparse
from pathlib import Path

from esp_harness.core.config import load_config
from esp_harness.core.ports import resolve_port
from esp_harness.exit_codes import OK, VERIFY_FAILED
from esp_harness.output import Output


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser("verify", help="Screenshot the device and diff against a golden.",
                       description="Capture device framebuffer and diff against a golden image.")
    p.add_argument("--port", default=None, help="Serial port (default: from harness.json)")
    p.add_argument("--out", default=None, help="Screenshot output path (default: .harness/latest.png)")
    p.add_argument("--golden", default=None,
                   help="Golden image to diff against (default: .harness/golden/<scene>.png). "
                        "Created automatically on first run.")
    p.add_argument("--no-golden", action="store_true",
                   help="Capture only, skip the golden diff. Reports status=captured, "
                        "never status=pass — this is a liveness smoke check, not a "
                        "verification. Used by `cycle` after every flash.")
    p.add_argument("--update-golden", action="store_true",
                   help="Overwrite the golden with this capture instead of diffing.")
    p.add_argument("--tolerance", type=float, default=1.5,
                   help="Max mean absolute per-channel difference (0-255) to still pass. "
                        "Default 1.5 absorbs clock digits and antialiasing jitter.")
    p.add_argument("--size", type=int, default=None,
                   help="Capture size (default: harness.json screen_size, or 480). Downsampling hides "
                        "exactly the defects a visual regression is meant to catch.")
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    cfg = load_config()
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
    out_path = args.out or ".harness/latest.png"
    out_full = Path(out_path)
    out_full.parent.mkdir(parents=True, exist_ok=True)

    from esp_harness.commands import screenshot as cmd_screenshot
    from esp_harness.commands.cycle import _SilentOutput

    fake_args = argparse.Namespace(
        port=port, out=out_full, size=size,
        baud=115200, timeout=None,
        json=False,
        verbose=getattr(args, "verbose", False),
    )
    fake_output: Output = (
        _SilentOutput(verbose=False) if output.json_mode else Output(json_mode=False, verbose=False)
    )
    code = cmd_screenshot.run(fake_args, fake_output)

    if code != OK:
        output.failure(exit_code=VERIFY_FAILED, error="Screenshot capture failed",
                       details={"screenshot_exit_code": code})
        return VERIFY_FAILED

    if getattr(args, "no_golden", False):
        # Deliberately NOT "pass": the whole reason this command was
        # rewritten is that it used to print pass without comparing
        # anything. A capture is evidence the device rendered, nothing more.
        output.success({"screenshot": str(out_full), "status": "captured"},
                       human=f"Captured {out_full} (no golden diff requested)")
        return OK

    return _diff_against_golden(args, cfg, port, out_full, output)


def _current_scene(port: str) -> str:
    """Best-effort scene id, so goldens are per-scene without the caller
    having to name them. Falls back to 'screen' if ?stat is unavailable."""
    try:
        import json as _json
        from esp_harness.core.console_session import ConsoleSession  # noqa: PLC0415

        # Talk to the session directly. Driving commands/console.run() and
        # scraping its stdout looks convenient but couples this to that
        # command's argparse surface — the same SimpleNamespace-shaped
        # coupling that has broken cycle/verify before (missing quiet/
        # baud/timeout fields), and it silently returned "screen" here.
        with ConsoleSession(port, baud=115200) as session:
            resp = session.send("?stat", timeout=3.0)
        raw = getattr(resp, "payload", None) or getattr(resp, "body", None) \
            or getattr(resp, "text", None) or ""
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
    """The actual verification.

    This used to be absent: `verify` captured a screenshot and
    unconditionally reported status=pass. A check that cannot fail is
    worse than no check, because it stops people looking — a clipped-glyph
    font bug shipped underneath dozens of green "Verified:" lines.
    """
    try:
        from PIL import Image, ImageChops  # type: ignore[import-untyped]
    except ImportError:
        output.failure(exit_code=VERIFY_FAILED,
                       error="Pillow is required for golden diffing (pip install Pillow)")
        return VERIFY_FAILED

    scene = _current_scene(port)
    golden = Path(args.golden) if getattr(args, "golden", None) \
        else Path(".harness/golden") / f"{scene}.png"

    if getattr(args, "update_golden", False) or not golden.exists():
        golden.parent.mkdir(parents=True, exist_ok=True)
        Image.open(shot).save(golden)
        reason = "updated" if getattr(args, "update_golden", False) else "created"
        output.success(
            {"screenshot": str(shot), "golden": str(golden), "scene": scene,
             "status": "baseline", "reason": reason},
            human=f"Golden {reason} for scene '{scene}': {golden} "
                  f"(no diff performed this run)",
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
    hist = diff.histogram()          # 3 channels x 256 buckets
    total = a.size[0] * a.size[1] * 3
    abs_sum = sum(i % 256 * n for i, n in enumerate(hist))
    mean_abs = abs_sum / total if total else 0.0
    worst = max((i % 256) for i, n in enumerate(hist) if n) if any(hist) else 0
    changed = sum(n for i, n in enumerate(hist) if (i % 256) > 8)
    changed_pct = 100.0 * changed / total if total else 0.0

    tol = getattr(args, "tolerance", 1.5)
    details = {
        "screenshot": str(shot), "golden": str(golden), "scene": scene,
        "mean_abs_diff": round(mean_abs, 3), "max_channel_diff": worst,
        "changed_pct": round(changed_pct, 3), "tolerance": tol,
    }
    if mean_abs > tol:
        dp = shot.with_name(shot.stem + "-diff.png")
        diff.save(dp)
        details["diff_image"] = str(dp)
        output.failure(exit_code=VERIFY_FAILED,
                       error=f"Visual regression on scene '{scene}': "
                             f"mean abs diff {mean_abs:.2f} > tolerance {tol}",
                       details=details)
        return VERIFY_FAILED

    output.success({**details, "status": "pass"},
                   human=f"Verified '{scene}' against {golden.name}: "
                         f"mean diff {mean_abs:.2f} <= {tol}")
    return OK
