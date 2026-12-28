"""`esp-harness doctor` — cross-platform, plugin-aware environment health check.

Probes core toolchain requirements (ESP-IDF across Windows EIM and POSIX
`idf-env.json`/`IDF_PATH`, cmake across PATH/EIM/`~/.espressif/tools`, pyserial,
project `harness.min_version` pin) plus checks contributed by active capability
plugins (e.g. `Pillow` only required when `display-lvgl` is enabled).
"""
from __future__ import annotations

import argparse
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from esp_harness import __version__
from esp_harness.core import idf_runner, plugins as plugins_mod
from esp_harness.core.config import HarnessConfig, load_config, version_satisfies
from esp_harness.exit_codes import GENERIC_ERROR, OK
from esp_harness.output import Output


def _tool_version(exe: str) -> str:
    try:
        out = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        blob = (out.stdout + out.stderr).splitlines()
        return blob[0].strip() if blob else ""
    except Exception:
        return ""


def _check_cmake() -> dict:
    p = shutil.which("cmake")
    if not p and sys.platform == "win32":
        for cand in sorted(Path("C:/Espressif/tools").glob("cmake/*/bin/cmake.exe")):
            if cand.is_file():
                p = str(cand)
                break
    if not p:
        idf_tools = Path(os.environ.get("IDF_TOOLS_PATH", str(Path.home() / ".espressif")))
        for pattern in ("tools/cmake/*/bin/cmake", "tools/cmake/*/CMake.app/Contents/bin/cmake"):
            for cand in sorted(idf_tools.glob(pattern)):
                if cand.is_file():
                    p = str(cand)
                    break
            if p:
                break
    if p:
        return {"name": "cmake", "status": "ok", "path": p, "version": _tool_version(p), "required": True}
    return {
        "name": "cmake",
        "status": "missing",
        "required": True,
        "hint": "Install cmake (macOS: `brew install cmake`, Linux: `apt install cmake`, Win: EIM/scoop).",
    }


def _read_idf_version(sdk: Path) -> str:
    ver_file = sdk / "version.txt"
    if ver_file.is_file():
        return ver_file.read_text(encoding="utf-8").strip().lstrip("v")
    vc = sdk / "tools" / "cmake" / "version.cmake"
    if vc.is_file():
        import re
        text = vc.read_text(encoding="utf-8", errors="replace")
        parts = [re.search(rf"IDF_VERSION_{k}\s+(\d+)", text) for k in ("MAJOR", "MINOR", "PATCH")]
        if all(parts):
            return ".".join(m.group(1) for m in parts if m is not None)
    return "?"


def _check_idf() -> dict:
    """Cross-platform ESP-IDF probe matching `esp_harness.core.idf_runner`."""
    if sys.platform == "win32":
        activate = list(Path("C:/Espressif/tools").glob("Microsoft.v*.PowerShell_profile.ps1"))
        if activate:
            latest = sorted(activate)[-1]
            ver = latest.stem.split(".PowerShell")[0].lstrip("Microsoft.v")
            return {"name": "esp-idf", "status": "ok", "path": str(latest), "version": ver, "required": True, "via": "EIM"}
    else:
        try:
            runner = idf_runner.PosixIdfRunner()
            sdk = runner._sdk()
            ver = _read_idf_version(sdk)
            return {
                "name": "esp-idf",
                "status": "ok",
                "path": str(sdk),
                "version": ver,
                "required": True,
                "via": "PosixIdfRunner",
            }
        except idf_runner.EnvError:
            pass

    idf_path = os.environ.get("IDF_PATH")
    if idf_path and (Path(idf_path) / "tools" / "idf.py").is_file():
        return {"name": "esp-idf", "status": "ok", "path": idf_path, "version": "?", "required": True, "via": "IDF_PATH"}

    for candidate in (Path.home() / "esp" / "esp-idf", Path.home() / "esp-idf"):
        if (candidate / "tools" / "idf.py").is_file():
            return {"name": "esp-idf", "status": "ok", "path": str(candidate), "version": "?", "required": True, "via": "conventional"}

    return {
        "name": "esp-idf",
        "status": "missing",
        "required": True,
        "hint": "Install ESP-IDF and set IDF_PATH (or register ~/.espressif/idf-env.json / EIM).",
    }


def _check_python_pkg(pkg_name: str, required: bool, hint: str) -> dict:
    try:
        mod = importlib.import_module(pkg_name)
        v = getattr(mod, "__version__", "?")
        return {"name": f"py:{pkg_name}", "status": "ok", "version": v, "required": required}
    except ImportError:
        return {"name": f"py:{pkg_name}", "status": "missing", "required": required, "hint": hint}


def _check_host_cc() -> dict:
    for cc in ("gcc", "clang", "cc"):
        p = shutil.which(cc)
        if p:
            return {"name": "host-cc", "status": "ok", "path": p, "version": _tool_version(p), "required": False}
    return {"name": "host-cc", "status": "missing", "required": False, "note": "only needed for host C tests / sim"}


def _check_serial_port() -> dict:
    try:
        from esp_harness.core import ports as ports_mod
        chosen, candidates = ports_mod.detect_one_esp_port()
        if chosen:
            return {
                "name": "esp32-port",
                "status": "ok",
                "path": chosen.port,
                "version": chosen.description,
                "required": False,
                "note": "device-connected workflows only",
            }
        if candidates:
            return {
                "name": "esp32-port",
                "status": "warn",
                "required": False,
                "note": f"{len(candidates)} candidate(s); bind via hardware.local.json or pass --port",
                "candidates": [c.port for c in candidates],
            }
        return {
            "name": "esp32-port",
            "status": "missing",
            "required": False,
            "note": "no ESP32 device connected; offline/sim workflows still work",
        }
    except Exception as e:
        return {"name": "esp32-port", "status": "missing", "required": False, "note": f"probe failed: {e}"}


def _check_harness_components() -> dict:
    toolkit_root = Path(__file__).resolve().parents[3]
    monorepo_root = toolkit_root.parents[1]
    console_comp = monorepo_root / "components" / "esp-harness-console"
    if console_comp.is_dir():
        return {
            "name": "esp-harness-components",
            "status": "ok",
            "path": str(monorepo_root / "components"),
            "required": False,
            "note": f"monorepo v4 components available at {monorepo_root}",
        }
    return {
        "name": "esp-harness-components",
        "status": "info",
        "required": False,
        "note": "standalone toolkit install; C components resolved via idf_component.yml or ESP_HARNESS_ROOT",
    }


def _check_version_pin(cfg: HarnessConfig | None) -> dict | None:
    if cfg is None or not cfg.harness_min_version:
        return None
    ok = version_satisfies(__version__, cfg.harness_min_version)
    return {
        "name": "harness-version-pin",
        "status": "ok" if ok else "missing",
        "version": __version__,
        "required": True,
        "note": f"project requires >= {cfg.harness_min_version}" if ok else f"installed {__version__} < required {cfg.harness_min_version}",
        "hint": "Upgrade esp-harness or run `esp-harness upgrade --check`" if not ok else "",
    }


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "doctor",
        help="Probe core + active-plugin dependencies and version pins.",
        description="Cross-platform environment health check respecting headless vs display plugin needs.",
    )
    p.add_argument("--project", type=Path, default=None, help="Project directory containing harness.json.")
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    proj = Path(args.project).resolve() if getattr(args, "project", None) else None
    cfg = load_config(proj)

    checks: list[dict] = [
        _check_idf(),
        _check_cmake(),
        _check_python_pkg("serial", required=True, hint="pip install pyserial"),
        _check_host_cc(),
        _check_serial_port(),
        _check_harness_components(),
    ]

    vpin = _check_version_pin(cfg)
    if vpin is not None:
        checks.append(vpin)

    # Delegate optional hardware/UI checks to active plugins so headless projects never require Pillow.
    for plugin in plugins_mod.active_plugins(cfg):
        if plugin.doctor_checks is not None:
            checks.extend(plugin.doctor_checks(cfg))

    if not output.json_mode:
        sym = {"ok": "[OK  ]", "warn": "[WARN]", "missing": "[MISS]", "info": "[INFO]"}
        for c in checks:
            tag = "REQ" if c.get("required") else "opt"
            line = f"  {sym.get(c['status'], '[?]')} ({tag}) {c['name']:<22}"
            if c.get("version"):
                line += f" {c['version']}"
            if c.get("path"):
                line += f"  ({c['path']})"
            print(line)
            if c.get("note"):
                print(f"          note:  {c['note']}")
            if c["status"] != "ok" and c.get("hint"):
                print(f"          hint:  {c['hint']}")
        print()

    failed_required = [c for c in checks if c["status"] == "missing" and c.get("required")]
    failed_optional = [c for c in checks if c["status"] == "missing" and not c.get("required")]
    warn = [c for c in checks if c["status"] == "warn"]
    n_ok = sum(1 for c in checks if c["status"] == "ok")

    overall = {
        "ok": len(failed_required) == 0,
        "toolkit_version": __version__,
        "profile": cfg.profile if cfg else "standalone",
        "n_checks": len(checks),
        "n_ok": n_ok,
        "n_warn": len(warn),
        "n_missing_required": len(failed_required),
        "n_missing_optional": len(failed_optional),
        "checks": checks,
    }

    if failed_required:
        output.failure(
            exit_code=GENERIC_ERROR,
            error=f"{len(failed_required)} required check(s) failed: "
            + ", ".join(c["name"] for c in failed_required),
            details=overall,
        )
        return GENERIC_ERROR
    output.success(
        overall,
        human=f"{n_ok}/{len(checks)} OK · {len(warn)} warn · {len(failed_optional)} optional missing",
    )
    return OK
