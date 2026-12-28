"""`esp-harness manifest` — single-shot capability discovery across core, plugins, boards, and device."""
from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from esp_harness import __version__
from esp_harness.core import board_packs, plugins as plugins_mod, ports as ports_mod
from esp_harness.core.config import PLUGIN_API_VERSION, load_config
from esp_harness.core.console_session import ConsoleSession
from esp_harness.exit_codes import AMBIGUOUS_DEVICE, NO_DEVICE, OK
from esp_harness.output import Output

MANIFEST_SCHEMA = "esp-harness-manifest/v2"

CORE_COMMANDS: list[dict[str, Any]] = [
    {
        "name": "port",
        "summary": "Enumerate or pick the ESP32 serial port.",
        "args": ["[list|pick]"],
        "exit_codes": [0, 10, 12],
        "layer": "core",
    },
    {
        "name": "build",
        "summary": "Run `idf.py build` via the toolkit's IDF env wrapper with provenance tracking.",
        "args": ["--project DIR"],
        "exit_codes": [0, 20, 100],
        "layer": "core",
    },
    {
        "name": "flash",
        "summary": "Flash firmware with git-hygiene production gate and stale-artifact checks.",
        "args": ["--project DIR", "[--port PORT]", "[--profile development|production]"],
        "exit_codes": [0, 3, 10, 11, 30],
        "layer": "core",
    },
    {
        "name": "monitor",
        "summary": "Capture serial output for N seconds.",
        "args": ["[--seconds N]", "[--until REGEX]", "[--port PORT]"],
        "exit_codes": [0, 10, 11, 40],
        "layer": "core",
    },
    {
        "name": "run",
        "summary": "build + flash + monitor in one go.",
        "args": ["--project DIR", "[--seconds N]", "[--until REGEX]"],
        "exit_codes": [0, 10, 20, 30, 40],
        "layer": "core",
    },
    {
        "name": "console",
        "summary": "Generic command channel. Send any console line, get OK/ERR + JSON.",
        "args": ["--cmd 'STRING' | --repl", "[--payload TAG]", "[--timeout SECS]", "[--raw]"],
        "exit_codes": [0, 10, 11],
        "layer": "core",
    },
    {
        "name": "manifest",
        "summary": "Dump core + active plugins + board packs + device capabilities as one JSON.",
        "args": ["[--no-device]", "[--project DIR]"],
        "exit_codes": [0, 10],
        "layer": "core",
        "notes": "Run first in every new AI session.",
    },
    {
        "name": "create",
        "summary": "Scaffold a headless, display, or multi-role project with harness.json v2.",
        "args": ["<name>", "[--profile headless|display|multi-role]", "[--board BOARD]", "[--caps CAPS]"],
        "exit_codes": [0, 1],
        "layer": "core",
    },
    {
        "name": "cycle",
        "summary": "Execute the full loop declared in harness.json agent.cycle.",
        "args": ["[--project DIR]", "[--port PORT]"],
        "exit_codes": [0, 10, 12, 20, 30, 50, 51],
        "layer": "core",
    },
    {
        "name": "verify",
        "summary": "Run pluggable verifier (command, console-assert, visual-golden, or plugin verifier).",
        "args": ["[--verifier NAME]", "[--cmd CMD]", "[--port PORT]"],
        "exit_codes": [0, 10, 50],
        "layer": "core",
    },
    {
        "name": "board",
        "summary": "Manage reusable Board Packs (list / show / probe / scaffold).",
        "args": ["list | show <id> | probe [--register ID] | scaffold <id>"],
        "exit_codes": [0, 1, 2, 10],
        "layer": "core",
    },
    {
        "name": "plugin",
        "summary": "Manage hardware capability plugins (list / enable / disable / scaffold).",
        "args": ["list | enable <id> | disable <id> | scaffold <id> [--register]"],
        "exit_codes": [0, 1, 2, 21],
        "layer": "core",
    },
    {
        "name": "devices",
        "summary": "Manage machine-wide device claims, local bindings, and firmware parity.",
        "args": ["list | claims | claim <id> --holder H --reason R | release <id>"],
        "exit_codes": [0, 2, 14],
        "layer": "core",
    },
    {
        "name": "recover",
        "summary": "Software USB-Serial-JTAG ROM recovery and chip MAC check (zero flash writes).",
        "args": ["[--port PORT]", "[--expected-mac MAC]"],
        "exit_codes": [0, 1, 10],
        "layer": "core",
    },
    {
        "name": "git-hygiene",
        "summary": "Config-driven git cleanliness check, production gate, and agent hook emitter.",
        "args": ["[--strict]", "[--production-gate --roles R]", "[--hook-stop]", "[--guard-cmd CMD]"],
        "exit_codes": [0, 3],
        "layer": "core",
    },
    {
        "name": "upgrade",
        "summary": "Audit or migrate a consumer project's harness.json and version pins.",
        "args": ["[--check | --dry-run | --apply]", "[--project DIR]", "[--to VER]"],
        "exit_codes": [0, 21, 60],
        "layer": "core",
    },
    {
        "name": "add",
        "summary": "Add a scaffold module to the project.",
        "args": ["<module>"],
        "exit_codes": [0, 1, 21],
        "layer": "core",
    },
    {
        "name": "remove",
        "summary": "Remove a scaffold module from the project.",
        "args": ["<module>"],
        "exit_codes": [0, 1, 21],
        "layer": "core",
    },
    {
        "name": "list-modules",
        "summary": "Show available scaffold modules and their install status.",
        "args": [],
        "exit_codes": [0],
        "layer": "core",
    },
    {
        "name": "backtrace",
        "summary": "Capture panic backtrace from serial / stdin and run addr2line.",
        "args": ["--monitor SECONDS | --stdin", "[--project DIR]", "[--elf PATH]"],
        "exit_codes": [0, 10, 11],
        "layer": "core",
    },
    {
        "name": "test",
        "summary": "Run pytest toolkit integration suite.",
        "args": ["[-k KEYWORD]", "[--verbose-pytest]"],
        "exit_codes": [0, 1],
        "layer": "core",
    },
    {
        "name": "doctor",
        "summary": "Cross-platform, plugin-aware environment & version-pin health check.",
        "args": ["[--project DIR]"],
        "exit_codes": [0, 1],
        "layer": "core",
    },
    {
        "name": "new",
        "summary": "(compat) Scaffold an ESP-IDF + LVGL project.",
        "args": ["<name>", "[--component-source vendor|link|depend]"],
        "exit_codes": [0, 1],
        "layer": "core",
    },
    {
        "name": "init",
        "summary": "(deprecated alias for `new`) Scaffold an ESP-IDF + LVGL project.",
        "args": ["<name>"],
        "exit_codes": [0, 1],
        "layer": "core",
    },
    {
        "name": "adversarial",
        "summary": "Run adversarial falsify/verify personas against a project or device.",
        "args": ["[--project DIR]", "[--port PORT]"],
        "exit_codes": [0, 1],
        "layer": "core",
    },
    {
        "name": "check",
        "summary": "Run cross-platform, agent-doc, and optional clang-tidy static checks.",
        "args": ["[--project DIR]", "[--clang-tidy]", "[--max-doc-kb N]"],
        "exit_codes": [0, 1],
        "layer": "core",
    },
    {
        "name": "clean-harness",
        "summary": "Prune old non-preserved files in .harness/ to stay within quota.",
        "args": ["[--project DIR]", "[--max-mb N]", "[--apply]"],
        "exit_codes": [0],
        "layer": "core",
    },
]


def build_toolkit_commands(cfg=None) -> list[dict[str, Any]]:
    """Aggregate core commands + all discovered built-in/installed plugin commands."""
    out = list(CORE_COMMANDS)
    seen = {str(c["name"]) for c in out}
    for plugin in plugins_mod.discover_plugins(cfg):
        for cmd in plugin.manifest_commands:
            cname = str(cmd["name"])
            if cname not in seen:
                out.append(dict(cmd))
                seen.add(cname)
    return out


# Static export kept for 1:1 parity with cli.build_parser() and check_manifest.py.
TOOLKIT_COMMANDS: list[dict[str, Any]] = build_toolkit_commands()


@dataclass
class DeviceManifest:
    commands: list[dict[str, object]] = field(default_factory=list)
    scenes: list[dict[str, object]] = field(default_factory=list)
    fetched_ok: bool = False
    fetch_error: str | None = None


def _fetch_device_manifest(port: str, baud: int, timeout: float, *, query_scenes: bool = True) -> DeviceManifest:
    dm = DeviceManifest()
    try:
        with ConsoleSession(port, baud=baud) as session:
            r1 = session.send("?help json", timeout=timeout, expect_payload="HELP")
            if r1.ok and r1.payload:
                try:
                    body = r1.payload.decode("utf-8", errors="replace").strip()
                    parsed = json.loads(body)
                    dm.commands = parsed.get("commands", [])
                except Exception as e:
                    dm.fetch_error = f"help parse: {e}"
            if query_scenes:
                r2 = session.send("scene list", timeout=timeout, expect_payload="SCENES")
                if r2.ok and r2.payload:
                    try:
                        body = r2.payload.decode("utf-8", errors="replace").strip()
                        parsed = json.loads(body)
                        dm.scenes = parsed.get("scenes", [])
                    except Exception as e:
                        dm.fetch_error = (dm.fetch_error or "") + f" scenes parse: {e}"
            dm.fetched_ok = bool(dm.fetch_error is None and (dm.commands or dm.scenes))
    except Exception as e:
        dm.fetch_error = str(e)
    return dm


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "manifest",
        help="Dump core + active plugins + board packs + device capabilities as one JSON.",
    )
    p.add_argument("--project", type=Path, default=None, help="Project directory containing harness.json.")
    p.add_argument("--port", default=None, help="Serial port (auto-detect if omitted).")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--timeout", type=float, default=5.0, help="Per-roundtrip timeout for device queries.")
    p.add_argument("--no-device", action="store_true", help="Skip device-side queries (toolkit-only manifest).")
    add_common_flags(p)


def _resolve_port(requested: str | None, output: Output) -> tuple[str | None, int]:
    if requested:
        return requested, OK
    chosen, candidates = ports_mod.detect_one_esp_port()
    if chosen is not None:
        return chosen.port, OK
    if not candidates:
        return None, NO_DEVICE
    output.failure(exit_code=AMBIGUOUS_DEVICE, error=f"Ambiguous: {len(candidates)} candidates. Pass --port.")
    return None, AMBIGUOUS_DEVICE


def run(args: argparse.Namespace, output: Output) -> int:
    started = time.monotonic()
    proj = Path(args.project).resolve() if getattr(args, "project", None) else None
    cfg = load_config(proj)

    all_plugins = plugins_mod.discover_plugins(cfg)
    active = [p for p in all_plugins if plugins_mod.is_plugin_active(p, cfg)]
    active_ids = {p.plugin_id for p in active}

    all_commands = build_toolkit_commands(cfg)
    active_commands = [
        c for c in all_commands if c.get("layer") != "plugin" or c.get("plugin") in active_ids
    ]

    packs = board_packs.list_board_packs(project_dir=cfg.config_path if cfg else proj)

    manifest: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "toolkit_version": __version__,
        "plugin_api": PLUGIN_API_VERSION,
        "toolkit_commands": all_commands,
        "active_commands": active_commands,
        "plugins": {
            "active": [p.summary(active=True) for p in active],
            "available": [p.summary(active=(p.plugin_id in active_ids)) for p in all_plugins],
        },
        "boards": [bp.to_summary() for bp in packs],
        "convention": {
            "bootstrap": ["Run esp-harness manifest --json at session start."],
            "cycle": "esp-harness cycle",
            "add_command": "console_protocol_register() in app code. Auto-surfaces in manifest.",
            "add_plugin": "esp-harness plugin enable <id> or esp-harness plugin scaffold <id> --register",
            "add_board": "esp-harness board probe -> esp-harness board scaffold <id>",
        },
    }

    if not args.no_device:
        port, code = ports_mod.resolve_port(
            args.port,
            config_port=cfg.port if cfg and cfg.port else None,
            board=cfg.board if cfg and cfg.board else None,
            project_dir=cfg.config_path if cfg else None,
            output=output,
            emit_failure=False,
        )
        if port is None:
            reason = (
                "Multiple ESP32 ports detected; pass --port or configure harness.json/hardware.local.json."
                if code == AMBIGUOUS_DEVICE
                else "No ESP32 port detected; pass --port or skip with --no-device."
            )
            manifest["device"] = {"available": False, "error": reason}
        else:
            query_scenes = not (cfg is not None and cfg.is_headless())
            dm = _fetch_device_manifest(port, args.baud, args.timeout, query_scenes=query_scenes)
            manifest["device"] = {
                "available": dm.fetched_ok,
                "port": port,
                "commands": dm.commands,
                "scenes": dm.scenes,
                "fetch_error": dm.fetch_error,
            }
    else:
        manifest["device"] = {"available": False, "skipped": True}

    manifest["project"] = (
        {
            "name": cfg.name,
            "schema": cfg.schema,
            "profile": cfg.profile,
            "board": cfg.board,
            "port": cfg.port,
            "capabilities": cfg.effective_capabilities(),
            "roles": sorted(cfg.roles.keys()),
            "modules": cfg.enabled_modules(),
            "cycle": cfg.agent_cycle,
            "verify": cfg.verify,
            "harness_min_version": cfg.harness_min_version,
        }
        if cfg
        else None
    )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    manifest["elapsed_ms"] = elapsed_ms

    dev_section = manifest.get("device")
    dev_cmds = dev_section.get("commands", []) if isinstance(dev_section, dict) else []
    dev_scenes = dev_section.get("scenes", []) if isinstance(dev_section, dict) else []
    output.success(
        manifest,
        human=(
            f"manifest v2: {len(active_commands)} active cmds ({len(all_commands)} total), "
            f"{len(active)} active plugins, {len(packs)} boards, "
            f"{len(dev_cmds)} device cmds, {len(dev_scenes)} scenes ({elapsed_ms} ms)"
        ),
    )
    return OK
