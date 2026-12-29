"""Pluggable capability-plugin discovery, lifecycle, and scaffolding engine.

Plugins decouple hardware/peripheral capabilities (display/LVGL, USB-HID, BLE,
CAN/TWAI, audio, IMU/PMU, custom instruments) from the business-agnostic
`esp-harness` microkernel.

Discovery sources (in deterministic order):
  1. Built-in first-party capability plugins (`esp_harness.plugins.*`)
  2. Installed Python packages exposing entry-point group `esp_harness.plugins`
  3. Local directory plugins declared in `harness.json` `plugins: [...]`
     (folder containing `plugin.json` + optional `plugin.py` exporting `PLUGIN`)
"""
from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from esp_harness.core.config import HarnessConfig, PLUGIN_API_VERSION
from esp_harness.output import Output

ENTRY_POINT_GROUP = "esp_harness.plugins"

RegisterCliFn = Callable[[Any, Callable[[argparse.ArgumentParser], None]], None]
DispatchFn = Callable[[str, argparse.Namespace, Output], int | None]
VerifierFn = Callable[[argparse.Namespace, HarnessConfig | None, Output], int]
DoctorFn = Callable[[HarnessConfig | None], list[dict[str, Any]]]


@dataclass
class HarnessPlugin:
    """Contract every built-in, entry-point, or local hardware plugin implements."""

    plugin_id: str
    version: str
    description: str
    capabilities: tuple[str, ...] = ()
    cmake_components: tuple[str, ...] = ()
    optional_deps: tuple[str, ...] = ()
    plugin_api: int = PLUGIN_API_VERSION
    source: str = "builtin"
    manifest_commands: tuple[dict[str, Any], ...] = ()
    register_cli: RegisterCliFn | None = None
    dispatch: DispatchFn | None = None
    verifiers: dict[str, VerifierFn] = field(default_factory=dict)
    doctor_checks: DoctorFn | None = None
    root_dir: Path | None = None

    def command_names(self) -> list[str]:
        return [str(c["name"]) for c in self.manifest_commands if "name" in c]

    def summary(self, *, active: bool = False) -> dict[str, Any]:
        return {
            "id": self.plugin_id,
            "version": self.version,
            "plugin_api": self.plugin_api,
            "description": self.description,
            "capabilities": list(self.capabilities),
            "cmake_components": list(self.cmake_components),
            "optional_deps": list(self.optional_deps),
            "commands": self.command_names(),
            "verifiers": sorted(self.verifiers.keys()),
            "source": self.source,
            "active": active,
        }


def _load_builtin_plugins() -> list[HarnessPlugin]:
    from esp_harness.plugins import (
        audio,
        bench_perf,
        can_bus,
        display_fb,
        display_lvgl,
        usb_hid,
    )

    return [
        display_lvgl.PLUGIN,
        display_fb.PLUGIN,
        audio.PLUGIN,
        usb_hid.PLUGIN,
        can_bus.PLUGIN,
        bench_perf.PLUGIN,
    ]


def _load_entrypoint_plugins(seen: set[str]) -> list[HarnessPlugin]:
    found: list[HarnessPlugin] = []
    try:
        eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:
        return found
    for ep in eps:
        if ep.name in seen:
            continue
        try:
            obj = ep.load()
            plugin = obj() if callable(obj) and not isinstance(obj, HarnessPlugin) else obj
            if isinstance(plugin, HarnessPlugin) and plugin.plugin_id not in seen:
                plugin.source = f"entry-point:{ep.name}"
                found.append(plugin)
                seen.add(plugin.plugin_id)
        except Exception:
            continue
    return found


def _expand_plugin_path(raw: str, config_dir: Path) -> Path:
    expanded = os.path.expandvars(raw)
    p = Path(expanded).expanduser()
    if not p.is_absolute():
        p = (config_dir / p).resolve()
    return p


def load_local_plugin(plugin_dir: Path) -> HarnessPlugin | None:
    """Load a local directory plugin containing `plugin.json` and optional `plugin.py`."""
    meta_path = plugin_dir / "plugin.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or not meta.get("id"):
        return None

    py_path = plugin_dir / "plugin.py"
    if py_path.is_file():
        mod_name = f"esp_harness_local_plugin_{re.sub(r'[^a-zA-Z0-9_]', '_', str(meta['id']))}"
        spec = importlib.util.spec_from_file_location(mod_name, py_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            candidate = getattr(mod, "PLUGIN", None)
            if isinstance(candidate, HarnessPlugin):
                candidate.source = f"local:{plugin_dir}"
                candidate.root_dir = plugin_dir
                return candidate

    return HarnessPlugin(
        plugin_id=str(meta["id"]),
        version=str(meta.get("version", "0.1.0")),
        description=str(meta.get("description", "")),
        capabilities=tuple(str(c) for c in meta.get("capabilities", [meta["id"]])),
        cmake_components=tuple(str(c) for c in meta.get("cmake_components", [])),
        optional_deps=tuple(str(d) for d in meta.get("optional_deps", [])),
        plugin_api=int(meta.get("plugin_api", PLUGIN_API_VERSION)),
        source=f"local:{plugin_dir}",
        manifest_commands=tuple(meta.get("commands", [])),
        root_dir=plugin_dir,
    )


def discover_plugins(cfg: HarnessConfig | None = None) -> list[HarnessPlugin]:
    """Return all discoverable plugins (built-in + installed entry-points + project-local)."""
    plugins: list[HarnessPlugin] = []
    seen: set[str] = set()

    for p in _load_builtin_plugins():
        plugins.append(p)
        seen.add(p.plugin_id)

    for p in _load_entrypoint_plugins(seen):
        plugins.append(p)

    if cfg is not None:
        for raw_entry in cfg.plugins:
            pdir = _expand_plugin_path(raw_entry, cfg.config_path)
            if pdir.is_dir():
                lp = load_local_plugin(pdir)
                if lp is not None and lp.plugin_id not in seen:
                    plugins.append(lp)
                    seen.add(lp.plugin_id)

    return plugins


def is_plugin_active(plugin: HarnessPlugin, cfg: HarnessConfig | None) -> bool:
    """Return True if `plugin` is active for `cfg` (or globally when no project config exists)."""
    if cfg is None:
        return True
    if plugin.source.startswith("local:"):
        return True
    active_caps = set(cfg.effective_capabilities())
    if plugin.plugin_id in active_caps:
        return True
    return any(cap in active_caps for cap in plugin.capabilities)


def active_plugins(cfg: HarnessConfig | None = None) -> list[HarnessPlugin]:
    return [p for p in discover_plugins(cfg) if is_plugin_active(p, cfg)]


def get_plugin(plugin_id: str, cfg: HarnessConfig | None = None) -> HarnessPlugin | None:
    for p in discover_plugins(cfg):
        if p.plugin_id == plugin_id or plugin_id in p.capabilities:
            return p
    return None


def get_verifier(name: str, cfg: HarnessConfig | None = None) -> VerifierFn | None:
    for p in discover_plugins(cfg):
        if name in p.verifiers:
            return p.verifiers[name]
    return None


def plugin_for_command(cmd_name: str, cfg: HarnessConfig | None = None) -> HarnessPlugin | None:
    for p in discover_plugins(cfg):
        if cmd_name in p.command_names():
            return p
    return None


def scaffold_plugin(target_dir: Path, plugin_id: str, *, description: str = "") -> list[str]:
    """Generate a ready-to-load local capability plugin skeleton (Python + C + pytest)."""
    slug = re.sub(r"[^a-zA-Z0-9_-]", "-", plugin_id.strip().lower()).strip("-")
    c_ident = re.sub(r"[^a-zA-Z0-9_]", "_", slug)
    if not slug:
        raise ValueError("plugin_id must contain alphanumeric characters")
    if target_dir.exists() and any(target_dir.iterdir()):
        raise FileExistsError(f"Target plugin directory already exists and is not empty: {target_dir}")

    desc = description or f"Hardware capability plugin for {slug}"
    created: list[str] = []

    def _write(rel: str, content: str) -> None:
        full = target_dir / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
        created.append(rel)

    _write(
        "plugin.json",
        json.dumps(
            {
                "schema": "esp-harness-plugin/v1",
                "id": slug,
                "version": "0.1.0",
                "plugin_api": PLUGIN_API_VERSION,
                "description": desc,
                "capabilities": [slug],
                "cmake_components": [f"c_component/esp-harness-{slug}"],
                "optional_deps": [],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
    )

    _write(
        "plugin.py",
        f'''"""esp-harness capability plugin: {slug}."""
from __future__ import annotations

import argparse
from esp_harness.core.plugins import HarnessPlugin
from esp_harness.exit_codes import OK
from esp_harness.output import Output


def _add_cli(sub, add_common_flags) -> None:
    p = sub.add_parser("{slug}", help="{desc}")
    p.add_argument("action", choices=["status"], default="status", nargs="?")
    add_common_flags(p)


def _dispatch(cmd_name: str, args: argparse.Namespace, output: Output) -> int | None:
    if cmd_name != "{slug}":
        return None
    output.success({{"plugin": "{slug}", "action": args.action}}, human="{slug}: ok")
    return OK


PLUGIN = HarnessPlugin(
    plugin_id="{slug}",
    version="0.1.0",
    description="{desc}",
    capabilities=("{slug}",),
    cmake_components=("c_component/esp-harness-{slug}",),
    manifest_commands=(
        {{
            "name": "{slug}",
            "summary": "{desc}",
            "args": ["[status]"],
            "exit_codes": [0, 10],
            "layer": "plugin",
            "plugin": "{slug}",
        }},
    ),
    register_cli=_add_cli,
    dispatch=_dispatch,
)
''',
    )

    _write(
        f"c_component/esp-harness-{slug}/CMakeLists.txt",
        f'''idf_component_register(
    SRCS "src/{c_ident}_console.c"
    INCLUDE_DIRS "include"
    REQUIRES esp-harness-console
)
''',
    )

    _write(
        f"c_component/esp-harness-{slug}/idf_component.yml",
        f'''version: "0.1.0"
description: "{desc}"
''',
    )

    _write(
        f"c_component/esp-harness-{slug}/include/harness/{c_ident}.h",
        f'''#pragma once

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {{
#endif

esp_err_t harness_{c_ident}_register_console(void);

#ifdef __cplusplus
}}
#endif
''',
    )

    _write(
        f"c_component/esp-harness-{slug}/src/{c_ident}_console.c",
        f'''#include "harness/{c_ident}.h"
#include "harness/console_protocol.h"

static int cmd_{c_ident}(const console_args_t *args)
{{
    (void)args;
    console_reply_ok("{{\\"plugin\\":\\"{slug}\\",\\"ready\\":true}}");
    return 0;
}}

esp_err_t harness_{c_ident}_register_console(void)
{{
    static const console_cmd_t cmd = {{
        .name = "{slug}",
        .fn = cmd_{c_ident},
        .help = "{desc}",
    }};
    console_protocol_register(&cmd);
    return ESP_OK;
}}
''',
    )

    _write(
        f"tests/test_{c_ident}_plugin.py",
        f'''from pathlib import Path
from esp_harness.core.plugins import load_local_plugin


def test_local_plugin_loads():
    plugin = load_local_plugin(Path(__file__).resolve().parents[1])
    assert plugin is not None
    assert plugin.plugin_id == "{slug}"
    assert "{slug}" in plugin.command_names()
''',
    )

    return created
