"""Top-level CLI dispatcher — microkernel core + dynamic hardware capability plugins."""
from __future__ import annotations

import argparse
import os
import sys
import traceback

if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        _reconf = getattr(_stream, "reconfigure", None)
        if callable(_reconf):
            try:
                _reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass
    try:
        os.system("chcp 65001 > NUL 2>&1")
    except Exception:
        pass

from esp_harness import __version__
from esp_harness.commands import add as cmd_add
from esp_harness.commands import adversarial as cmd_adversarial
from esp_harness.commands import backtrace as cmd_backtrace
from esp_harness.commands import board as cmd_board
from esp_harness.commands import build as cmd_build
from esp_harness.commands import check as cmd_check
from esp_harness.commands import clean_harness as cmd_clean_harness
from esp_harness.commands import console as cmd_console
from esp_harness.commands import create as cmd_create
from esp_harness.commands import cycle as cmd_cycle
from esp_harness.commands import devices as cmd_devices
from esp_harness.commands import doctor as cmd_doctor
from esp_harness.commands import flash as cmd_flash
from esp_harness.commands import git_hygiene as cmd_git_hygiene
from esp_harness.commands import init as cmd_init
from esp_harness.commands import list_modules as cmd_list_modules
from esp_harness.commands import manifest as cmd_manifest
from esp_harness.commands import monitor as cmd_monitor
from esp_harness.commands import new as cmd_new
from esp_harness.commands import plugin as cmd_plugin
from esp_harness.commands import port as cmd_port
from esp_harness.commands import recover as cmd_recover
from esp_harness.commands import remove_mod as cmd_remove
from esp_harness.commands import run as cmd_run
from esp_harness.commands import test as cmd_test
from esp_harness.commands import upgrade as cmd_upgrade
from esp_harness.commands import verify as cmd_verify
from esp_harness.core import plugins as plugins_mod
from esp_harness.core.config import load_config
from esp_harness.core.win_console import hide_child_consoles
from esp_harness.exit_codes import CLI_MISUSE, GENERIC_ERROR, PLUGIN_DISABLED
from esp_harness.output import Output

hide_child_consoles()

_CORE_DISPATCH = {
    "port": cmd_port,
    "build": cmd_build,
    "flash": cmd_flash,
    "monitor": cmd_monitor,
    "run": cmd_run,
    "console": cmd_console,
    "manifest": cmd_manifest,
    "backtrace": cmd_backtrace,
    "new": cmd_new,
    "init": cmd_init,
    "create": cmd_create,
    "add": cmd_add,
    "remove": cmd_remove,
    "doctor": cmd_doctor,
    "test": cmd_test,
    "adversarial": cmd_adversarial,
    "list-modules": cmd_list_modules,
    "cycle": cmd_cycle,
    "verify": cmd_verify,
    "check": cmd_check,
    "clean-harness": cmd_clean_harness,
    "board": cmd_board,
    "plugin": cmd_plugin,
    "devices": cmd_devices,
    "recover": cmd_recover,
    "git-hygiene": cmd_git_hygiene,
    "upgrade": cmd_upgrade,
}


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Emit a single JSON object to stdout.")
    parser.add_argument("--verbose", "-v", action="store_true", help="Show diagnostic logs on stderr.")


def build_parser(cfg=None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="esp-harness",
        description="Business-agnostic AI-driven ESP-IDF hardware-in-the-loop harness.",
    )
    parser.add_argument("--version", action="version", version=f"esp-harness {__version__}")

    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    for mod in _CORE_DISPATCH.values():
        mod.add_subparser(sub, _add_common_flags)

    for plugin in plugins_mod.discover_plugins(cfg):
        if plugin.register_cli is not None:
            plugin.register_cli(sub, _add_common_flags)

    return parser


def main(argv: list[str] | None = None) -> int:
    cfg = load_config()
    parser = build_parser(cfg)
    args = parser.parse_args(argv)

    output = Output(json_mode=getattr(args, "json", False), verbose=getattr(args, "verbose", False))

    try:
        core_mod = _CORE_DISPATCH.get(args.command)
        if core_mod is not None:
            exit_code = core_mod.run(args, output)
        else:
            plugin = plugins_mod.plugin_for_command(args.command, cfg)
            if plugin is None or plugin.dispatch is None:
                parser.print_help(sys.stderr)
                exit_code = CLI_MISUSE
            elif cfg is not None and not cfg.is_legacy_v1 and not plugins_mod.is_plugin_active(plugin, cfg):
                output.failure(
                    exit_code=PLUGIN_DISABLED,
                    error=(
                        f"Command '{args.command}' belongs to plugin '{plugin.plugin_id}', "
                        f"which is not enabled in {cfg.config_path / 'harness.json'}."
                    ),
                    details={"plugin": plugin.plugin_id, "command": args.command, "profile": cfg.profile},
                    human=f"Run `esp-harness plugin enable {plugin.plugin_id}` to activate it for this project.",
                )
                exit_code = PLUGIN_DISABLED
            else:
                res = plugin.dispatch(args.command, args, output)
                exit_code = CLI_MISUSE if res is None else res
    except KeyboardInterrupt:
        output.failure(exit_code=GENERIC_ERROR, error="Interrupted by user")
        exit_code = GENERIC_ERROR
    except SystemExit:
        raise
    except Exception as e:
        details: dict[str, object] = {"exception_type": type(e).__name__}
        if output.verbose:
            details["traceback"] = traceback.format_exc()
        output.failure(exit_code=GENERIC_ERROR, error=str(e), details=details)
        exit_code = GENERIC_ERROR

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
