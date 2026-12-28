"""Cross-platform release & version-parity checker for esp-harness.

Verifies or updates a single source of truth version across:
  - tools/esp-harness/pyproject.toml
  - components/*/idf_component.yml
  - README.md ("Current release" badge/table line)

Usage:
    python tools/release.py --check
    python tools/release.py --bump 4.0.0
    python tools/release.py --check --run-gates
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "tools" / "esp-harness" / "pyproject.toml"
README = ROOT / "README.md"
COMPONENTS_DIR = ROOT / "components"

_PYPROJECT_VER_RE = re.compile(r'^(version\s*=\s*")([^"]+)(")', re.MULTILINE)
_YAML_VER_RE = re.compile(r'^(version:\s*")([^"]+)(")', re.MULTILINE)
_README_VER_RE = re.compile(r"(\*\*Current release\*\*\s*\|\s*`v)([^`]+)(`)")


def read_pyproject_version() -> str:
    m = _PYPROJECT_VER_RE.search(PYPROJECT.read_text(encoding="utf-8"))
    if not m:
        raise ValueError(f"Cannot locate version in {PYPROJECT}")
    return m.group(2)


def component_manifest_files() -> list[Path]:
    out: list[Path] = []
    for yml in sorted(COMPONENTS_DIR.glob("*/idf_component.yml")):
        if _YAML_VER_RE.search(yml.read_text(encoding="utf-8")):
            out.append(yml)
    return out


def check_parity() -> tuple[bool, dict[str, str]]:
    expected = read_pyproject_version()
    versions: dict[str, str] = {"pyproject.toml": expected}
    for yml in component_manifest_files():
        m = _YAML_VER_RE.search(yml.read_text(encoding="utf-8"))
        versions[yml.relative_to(ROOT).as_posix()] = m.group(2) if m else "missing"
    rm = _README_VER_RE.search(README.read_text(encoding="utf-8"))
    if rm:
        versions["README.md"] = rm.group(2)
    ok = all(v == expected for v in versions.values())
    return ok, versions


def bump_all(new_version: str) -> list[str]:
    clean = new_version.lstrip("v")
    if not re.match(r"^\d+\.\d+\.\d+", clean):
        raise ValueError(f"Invalid semver: {new_version}")
    touched: list[str] = []

    text = PYPROJECT.read_text(encoding="utf-8")
    updated = _PYPROJECT_VER_RE.sub(rf"\g<1>{clean}\g<3>", text, count=1)
    if updated != text:
        PYPROJECT.write_text(updated, encoding="utf-8")
        touched.append(PYPROJECT.relative_to(ROOT).as_posix())

    for yml in component_manifest_files():
        t = yml.read_text(encoding="utf-8")
        u = _YAML_VER_RE.sub(rf"\g<1>{clean}\g<3>", t, count=1)
        if u != t:
            yml.write_text(u, encoding="utf-8")
            touched.append(yml.relative_to(ROOT).as_posix())

    if README.is_file():
        t = README.read_text(encoding="utf-8")
        u = _README_VER_RE.sub(rf"\g<1>{clean}\g<3>", t, count=1)
        if u != t:
            README.write_text(u, encoding="utf-8")
            touched.append(README.relative_to(ROOT).as_posix())

    return touched


def run_gates() -> int:
    venv_dir = ROOT / "tools" / "esp-harness" / ".venv"
    py = venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    python_exe = str(py if py.is_file() else Path(sys.executable))
    ruff_exe = str(venv_dir / ("Scripts/ruff.exe" if sys.platform == "win32" else "bin/ruff"))
    mypy_exe = str(venv_dir / ("Scripts/mypy.exe" if sys.platform == "win32" else "bin/mypy"))

    steps = [
        ("manifest", [python_exe, "check_manifest.py"], ROOT / "tools" / "esp-harness"),
        ("ruff", [ruff_exe, "check", "src", "tests"], ROOT / "tools" / "esp-harness"),
        ("mypy", [mypy_exe, "src/esp_harness"], ROOT / "tools" / "esp-harness"),
        ("pytest", [python_exe, "-m", "pytest", "-q"], ROOT),
    ]
    for label, cmd, cwd in steps:
        print(f"=== gate: {label} ===")
        res = subprocess.run(cmd, cwd=str(cwd), check=False)
        if res.returncode != 0:
            print(f"FAIL: gate '{label}' exited {res.returncode}")
            return res.returncode
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Cross-platform esp-harness release & version parity tool.")
    p.add_argument("--bump", default=None, help="Set version across pyproject.toml, all idf_component.yml, and README.md.")
    p.add_argument("--check", action="store_true", help="Verify all version files match pyproject.toml.")
    p.add_argument("--run-gates", action="store_true", help="Run check_manifest, ruff, mypy, and pytest.")
    args = p.parse_args(argv)

    if args.bump:
        touched = bump_all(args.bump)
        print(f"Bumped to {args.bump.lstrip('v')}; updated: {touched}")

    ok, versions = check_parity()
    for path, ver in versions.items():
        print(f"  {path:52s} {ver}")
    if not ok:
        print("FAIL: version drift detected across manifests. Run `python tools/release.py --bump <ver>`.")
        return 1

    if args.run_gates:
        return run_gates()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
