"""Invoke ESP-IDF tooling from a clean subprocess (Windows EIM + POSIX SDK).

Windows:
    Activates the EIM-generated PowerShell profile once per process, caches
    the resulting env vars, strips `MSYSTEM` (so Git Bash / MSYS never causes
    `idf.py` to silently exit 0 without building), and forces UTF-8 I/O.

POSIX (Linux / macOS / WSL):
    Discovers an already-installed ESP-IDF SDK (`IDF_PATH`, `PATH` `idf.py`,
    `~/.espressif/idf-env.json`, or `~/esp/esp-idf`), activates `export.sh`
    in a clean bash subshell, and caches the resulting environment.

This module never downloads or installs toolchains automatically.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Iterable

from esp_harness.core.win_console import hide_child_consoles

hide_child_consoles()

# Default EIM-generated profile on Windows. Override with ESP_HARNESS_EIM_PROFILE.
DEFAULT_EIM_PROFILE = Path(r"C:\Espressif\tools\Microsoft.v6.0.1.PowerShell_profile.ps1")

_cached_env: dict[str, str] | None = None
_posix_runner: "PosixIdfRunner | None" = None


class EnvError(RuntimeError):
    """Raised when the ESP-IDF environment cannot be established."""


class PosixIdfRunner:
    """Activate an already-installed POSIX ESP-IDF SDK via export.sh."""

    def __init__(
        self,
        environ: dict[str, str] | None = None,
        home: Path | str | None = None,
    ) -> None:
        self.environ = dict(os.environ if environ is None else environ)
        self.home = Path.home() if home is None else Path(home)
        self._cached_env: dict[str, str] | None = None

    def _sdk(self) -> Path:
        explicit = self.environ.get("IDF_PATH")
        if explicit:
            sdk = Path(explicit).expanduser()
            if not (sdk / "tools" / "idf.py").is_file():
                raise EnvError("IDF_PATH has no tools/idf.py; no SDK selected")
            return sdk.resolve()

        on_path = shutil.which("idf.py", path=self.environ.get("PATH", ""))
        if on_path:
            sdk = Path(on_path).resolve().parent.parent
            if (sdk / "export.sh").is_file():
                return sdk

        tools = Path(self.environ.get("IDF_TOOLS_PATH", str(self.home / ".espressif")))
        registry = tools / "idf-env.json"
        candidates: list[Path] = []
        if registry.is_file():
            try:
                doc = json.loads(registry.read_text(encoding="utf-8"))
                candidates = [
                    Path(row["path"]).expanduser()
                    for row in doc.get("idfInstalled", {}).values()
                    if isinstance(row, dict) and isinstance(row.get("path"), str)
                ]
            except (ValueError, OSError) as err:
                raise EnvError(f"Cannot read installed IDF registry: {err}") from err

        candidates = list(
            dict.fromkeys(p.resolve() for p in candidates if (p / "tools" / "idf.py").is_file())
        )
        if not candidates:
            default = self.home / "esp" / "esp-idf"
            if (default / "tools" / "idf.py").is_file():
                candidates = [default]
        if len(candidates) != 1:
            raise EnvError(
                "No unique installed ESP-IDF SDK; set IDF_PATH (nothing installed automatically)"
            )
        return candidates[0]

    def _python_env(self, sdk: Path) -> Path:
        explicit = self.environ.get("IDF_PYTHON_ENV_PATH")
        if explicit:
            selected = Path(explicit).expanduser()
        else:
            version_file = sdk / "tools" / "cmake" / "version.cmake"
            text = version_file.read_text(encoding="utf-8") if version_file.is_file() else ""
            parts = [
                re.search(r"IDF_VERSION_" + field + r"\s+(\d+)", text)
                for field in ("MAJOR", "MINOR")
            ]
            if not all(parts):
                raise EnvError("Cannot determine SDK major/minor; set IDF_PYTHON_ENV_PATH")
            version = ".".join(part.group(1) for part in parts if part is not None)
            tools = Path(self.environ.get("IDF_TOOLS_PATH", str(self.home / ".espressif")))
            candidates = [
                p
                for p in (tools / "python_env").glob(f"idf{version}_py*_env")
                if (p / "bin" / "python").is_file()
            ]
            if len(candidates) != 1:
                raise EnvError(
                    "No unique existing IDF Python environment; set IDF_PYTHON_ENV_PATH"
                )
            selected = candidates[0]
        if not (selected / "bin" / "python").is_file():
            raise EnvError("IDF Python environment has no bin/python")
        return selected

    def _environment(self) -> dict[str, str]:
        if self._cached_env is not None:
            return self._cached_env
        sdk = self._sdk()
        venv = self._python_env(sdk)
        if not (sdk / "export.sh").is_file():
            raise EnvError("Installed SDK has no export.sh")

        env = dict(
            self.environ,
            IDF_PATH=str(sdk),
            IDF_PYTHON_ENV_PATH=str(venv),
            PYTHONUTF8="1",
            PYTHONIOENCODING="utf-8",
        )
        env.pop("MSYSTEM", None)
        env["PATH"] = str(venv / "bin") + os.pathsep + env.get("PATH", "")

        script = (
            'set -e\n'
            'source "$1/export.sh" >/dev/null\n'
            '"$2" -c \'import json,os; print(json.dumps(dict(os.environ)))\''
        )
        try:
            done = subprocess.run(
                ["bash", "-c", script, "idf-activate", str(sdk), str(venv / "bin" / "python")],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=30,
            )
            if done.returncode:
                raise EnvError(f"IDF activation failed ({done.returncode}): {done.stderr[-2000:]}")
            active = json.loads(done.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as err:
            raise EnvError(f"Cannot activate installed IDF: {err}") from err

        if not isinstance(active, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in active.items()
        ):
            raise EnvError("IDF activation returned invalid environment")
        if active.get("IDF_PATH") != str(sdk) or active.get("IDF_PYTHON_ENV_PATH") != str(venv):
            raise EnvError("IDF activation changed the selected SDK or Python environment")
        active.pop("MSYSTEM", None)
        active.setdefault("PYTHONUTF8", "1")
        active.setdefault("PYTHONIOENCODING", "utf-8")
        self._cached_env = active
        return active

    def get_python_exe(self) -> Path:
        return Path(self._environment()["IDF_PYTHON_ENV_PATH"]) / "bin" / "python"

    def get_idf_py(self) -> Path:
        return Path(self._environment()["IDF_PATH"]) / "tools" / "idf.py"

    def get_idf_version(self) -> str:
        return self._environment().get("ESP_IDF_VERSION", "?")

    def build_subprocess_env(self) -> dict[str, str]:
        return dict(self._environment())

    def run_idf(
        self,
        args: list[str],
        *,
        project_dir: Path | str,
        capture: bool = True,
        timeout: int | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = self.build_subprocess_env()
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(self.get_python_exe()), str(self.get_idf_py()), *(str(a) for a in args)],
            cwd=str(project_dir),
            env=env,
            capture_output=capture,
            timeout=timeout,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )


def _find_eim_profile() -> Path:
    override = os.environ.get("ESP_HARNESS_EIM_PROFILE")
    if override:
        p = Path(override)
        if not p.exists():
            raise EnvError(f"ESP_HARNESS_EIM_PROFILE points to missing file: {p}")
        return p
    if DEFAULT_EIM_PROFILE.exists():
        return DEFAULT_EIM_PROFILE
    candidates = sorted(Path(r"C:\Espressif\tools").glob("Microsoft.v*.PowerShell_profile.ps1"))  # harness: allow-hardcode
    if candidates:
        return candidates[-1]
    raise EnvError(
        "No EIM profile found. Looked at "
        f"{DEFAULT_EIM_PROFILE} and C:\\Espressif\\tools\\Microsoft.v*.PowerShell_profile.ps1. "
        "Re-run EIM installer or set ESP_HARNESS_EIM_PROFILE."
    )


def _get_windows_idf_env() -> dict[str, str]:
    global _cached_env
    if _cached_env is not None:
        return _cached_env

    profile = _find_eim_profile()
    script = (
        f". '{profile}' *>$null; "
        "Get-ChildItem env: | ForEach-Object { \"$($_.Name)=$($_.Value)\" }"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except FileNotFoundError as e:
        raise EnvError("'powershell' not found on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise EnvError("EIM activation timed out after 30s") from e

    if result.returncode != 0:
        raise EnvError(f"EIM activation failed (exit {result.returncode}):\n{result.stderr}")

    env: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            k = k.strip()
            v = v.strip()
            if k:
                env[k] = v

    if "IDF_PATH" not in env or "IDF_PYTHON_ENV_PATH" not in env:
        raise EnvError(
            "EIM activation didn't yield IDF_PATH/IDF_PYTHON_ENV_PATH. "
            f"Got keys: {sorted(env.keys())[:20]}…"
        )

    _cached_env = env
    return env


def _get_posix_runner() -> PosixIdfRunner:
    global _posix_runner
    if _posix_runner is None:
        _posix_runner = PosixIdfRunner()
    return _posix_runner


def _get_idf_env() -> dict[str, str]:
    if sys.platform == "win32":
        return _get_windows_idf_env()
    return _get_posix_runner().build_subprocess_env()


def get_python_exe() -> Path:
    """Path to the ESP-IDF venv's python executable."""
    if sys.platform != "win32":
        return _get_posix_runner().get_python_exe()
    env = _get_windows_idf_env()
    return Path(env["IDF_PYTHON_ENV_PATH"]) / "Scripts" / "python.exe"


def get_idf_py() -> Path:
    """Path to <IDF_PATH>/tools/idf.py."""
    if sys.platform != "win32":
        return _get_posix_runner().get_idf_py()
    env = _get_windows_idf_env()
    return Path(env["IDF_PATH"]) / "tools" / "idf.py"


def get_idf_version() -> str:
    """Reported by IDF activation (e.g. '5.5' or '6.0')."""
    return _get_idf_env().get("ESP_IDF_VERSION", "?")


def build_subprocess_env() -> dict[str, str]:
    """Merge current os.environ with IDF env, stripping MSYSTEM and forcing UTF-8."""
    merged = os.environ.copy()
    merged.update(_get_idf_env())
    # idf.py silently exits 0 without compiling when MSYSTEM is present
    # (common under Git Bash / MSYS2 terminals on Windows).
    for key in list(merged.keys()):
        if key.upper() == "MSYSTEM":
            merged.pop(key, None)
    merged["PYTHONUTF8"] = "1"
    merged["PYTHONIOENCODING"] = "utf-8"
    return merged


def run_idf(
    args: Iterable[str],
    *,
    project_dir: Path,
    capture: bool = True,
    timeout: float | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `idf.py <args>` in `project_dir`. Returns CompletedProcess (text mode)."""
    python_exe = get_python_exe()
    idf_py = get_idf_py()
    env = build_subprocess_env()
    if extra_env:
        env.update(extra_env)

    cmd = [str(python_exe), str(idf_py), *[str(a) for a in args]]
    return subprocess.run(
        cmd,
        cwd=str(project_dir),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=capture,
        timeout=timeout,
        check=False,
    )


def run_idf_streaming(
    args: Iterable[str],
    *,
    project_dir: Path,
    on_line: Callable[[str], None] | None = None,
    on_stderr: Callable[[str], None] | None = None,
    timeout: float | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, list[str]]:
    """Like `run_idf` but streams output line-by-line. Returns `(returncode, all_lines)`.

    When `on_stderr` is provided, stdout and stderr are read on independent threads
    so callers keep clean stdout/stderr separation (instead of merging stderr into
    stdout). Existing callers that pass only `on_line` retain combined streaming.
    """
    python_exe = get_python_exe()
    idf_py = get_idf_py()
    env = build_subprocess_env()
    if extra_env:
        env.update(extra_env)

    cmd = [str(python_exe), str(idf_py), *[str(a) for a in args]]
    split = on_stderr is not None
    proc = subprocess.Popen(
        cmd,
        cwd=str(project_dir),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if split else subprocess.STDOUT,
        bufsize=1,
    )
    lines: list[str] = []
    lock = threading.Lock()

    def _drain(stream: Any, callback: Callable[[str], None] | None) -> None:
        if stream is None:
            return
        for raw in stream:
            line = raw.rstrip("\r\n")
            with lock:
                lines.append(line)
            if callback is not None:
                callback(line)

    try:
        if split:
            t_out = threading.Thread(target=_drain, args=(proc.stdout, on_line), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, on_stderr), daemon=True)
            t_out.start()
            t_err.start()
            proc.wait(timeout=timeout)
            t_out.join(timeout=5.0)
            t_err.join(timeout=5.0)
        else:
            _drain(proc.stdout, on_line)
            proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    return proc.returncode, lines
