"""Capability plugin: `display-lvgl` (screenshot, tap, sim, pixel-compare, visual-golden verifier)."""
from __future__ import annotations

import argparse
import importlib
from pathlib import Path
from typing import Any

from esp_harness.core.config import HarnessConfig
from esp_harness.core.pixel_compare import compare_pixels, write_manifest
from esp_harness.core.plugins import HarnessPlugin
from esp_harness.exit_codes import CLI_MISUSE, OK, REGRESSION_FAILED
from esp_harness.output import Output


def _register_cli(sub: Any, add_common_flags: Any) -> None:
    from esp_harness.commands import screenshot as cmd_screenshot
    from esp_harness.commands import sim as cmd_sim
    from esp_harness.commands import tap as cmd_tap

    cmd_tap.add_subparser(sub, add_common_flags)
    cmd_screenshot.add_subparser(sub, add_common_flags)
    cmd_sim.add_subparser(sub, add_common_flags)

    p = sub.add_parser(
        "pixel-compare",
        help="Offline pixel-for-pixel comparison of screenshots, directories, or SHA-256 manifests.",
    )
    p.add_argument("before", help="Baseline image, directory, or *.pix.json manifest.")
    p.add_argument("after", nargs="?", default=None, help="Comparison image, directory, or *.pix.json manifest.")
    p.add_argument(
        "--write-manifest",
        type=Path,
        default=None,
        help="Write a {relpath: sha256} manifest for `before` directory instead of comparing.",
    )
    add_common_flags(p)


def _run_pixel_compare(args: argparse.Namespace, output: Output) -> int:
    if args.write_manifest is not None:
        manifest = write_manifest(args.before, args.write_manifest)
        output.success(
            {"manifest": str(args.write_manifest), "count": len(manifest)},
            human=f"Wrote pixel manifest ({len(manifest)} files) to {args.write_manifest}",
        )
        return OK
    if not args.after:
        output.failure(exit_code=CLI_MISUSE, error="Provide both <before> and <after>, or --write-manifest PATH")
        return CLI_MISUSE
    try:
        result = compare_pixels(args.before, args.after)
    except (ValueError, RuntimeError) as exc:
        output.failure(exit_code=CLI_MISUSE, error=str(exc))
        return CLI_MISUSE
    if not result["ok"]:
        output.failure(
            exit_code=REGRESSION_FAILED,
            error=f"Pixel comparison found {result['different']} difference(s)",
            details=result,
        )
        return REGRESSION_FAILED
    output.success(result, human=f"pixel-compare OK ({result['compared']} identical)")
    return OK


def _dispatch(cmd_name: str, args: argparse.Namespace, output: Output) -> int | None:
    if cmd_name == "tap":
        from esp_harness.commands import tap as cmd_tap
        return cmd_tap.run(args, output)
    if cmd_name == "screenshot":
        from esp_harness.commands import screenshot as cmd_screenshot
        return cmd_screenshot.run(args, output)
    if cmd_name == "sim":
        from esp_harness.commands import sim as cmd_sim
        return cmd_sim.run(args, output)
    if cmd_name == "pixel-compare":
        return _run_pixel_compare(args, output)
    return None


def _verify_visual_golden(args: argparse.Namespace, cfg: HarnessConfig | None, output: Output) -> int:
    from esp_harness.commands.verify import run_visual_golden
    return run_visual_golden(args, cfg, output)


def _doctor_checks(cfg: HarnessConfig | None) -> list[dict[str, Any]]:
    required = bool(cfg is not None and cfg.has_capability("display-lvgl"))
    try:
        mod = importlib.import_module("PIL")
        return [
            {
                "name": "py:PIL",
                "status": "ok",
                "version": getattr(mod, "__version__", "?"),
                "required": required,
                "plugin": "display-lvgl",
                "note": "required only when display-lvgl plugin is active",
            }
        ]
    except ImportError:
        return [
            {
                "name": "py:PIL",
                "status": "missing",
                "required": required,
                "plugin": "display-lvgl",
                "hint": "pip install 'esp-harness[display]'",
            }
        ]


PLUGIN = HarnessPlugin(
    plugin_id="display-lvgl",
    version="4.0.0",
    description="LVGL display tooling: framebuffer screenshot, touch tap, host SDL2 sim, pixel-compare, and visual-golden verifier.",
    capabilities=("display-lvgl", "display", "touch", "sim"),
    cmake_components=("components/esp-harness-ui", "components/esp-harness-core"),
    optional_deps=("Pillow>=10.0",),
    manifest_commands=(
        {
            "name": "tap",
            "summary": "Synthesise a touch tap via the firmware's `tap` command.",
            "args": ["[--at X,Y]", "[--count N]"],
            "exit_codes": [0, 10, 11],
            "layer": "plugin",
            "plugin": "display-lvgl",
        },
        {
            "name": "screenshot",
            "summary": "Pull a framebuffer PNG via the `?dump` command.",
            "args": ["--out PATH.png", "[--size N]"],
            "exit_codes": [0, 10, 11],
            "layer": "plugin",
            "plugin": "display-lvgl",
        },
        {
            "name": "sim",
            "summary": "Drive the host LVGL simulator (snapshot / diff / update-golden).",
            "args": [
                "snapshot --scene N --out PATH.bmp [--ms MS]",
                "diff --scenes a,b,c [--golden DIR]",
                "update-golden --scenes a,b,c [--golden DIR]",
                "record --scene N --frames F --interval MS --out DIR",
            ],
            "exit_codes": [0, 1, 21],
            "layer": "plugin",
            "plugin": "display-lvgl",
        },
        {
            "name": "pixel-compare",
            "summary": "Offline pixel-for-pixel diff of screenshots, directories, or SHA-256 manifests.",
            "args": ["<before>", "<after> | --write-manifest PATH"],
            "exit_codes": [0, 2, 4],
            "layer": "plugin",
            "plugin": "display-lvgl",
        },
    ),
    register_cli=_register_cli,
    dispatch=_dispatch,
    verifiers={"visual-golden": _verify_visual_golden},
    doctor_checks=_doctor_checks,
)
