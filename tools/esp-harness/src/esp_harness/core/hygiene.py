"""Repository hygiene, cross-platform checks, agent-doc checks, and .harness/ quota."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Patterns flagged by cross-platform static scan on Python tools
_HARDCODED_WIN_DRIVE_RE = re.compile(r"""^[A-Za-z]:\\""")
_HARDCODED_COM_PORT_RE = re.compile(r"""^COM\d+$""")
_UNGUARDED_WIN_IMPORT_RE = re.compile(r"^\s*import\s+(msvcrt|winreg|winsound)\b")

_AGENT_DOC_MAX_BYTES = 16 * 1024  # 16 KB budget for concise agent instructions
_MD_PATH_RE = re.compile(r"`([A-Za-z0-9_./-]+\.(?:py|c|h|md|yml|yaml|json|ps1|sh|cmake))`")


@dataclass
class HygieneFinding:
    category: str
    path: str
    line: int | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "path": self.path,
            "line": self.line,
            "message": self.message,
        }


def _ast_string_literals(source: str) -> list[tuple[int, str]]:
    """Return non-docstring, non-comment string literal values with line numbers."""
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                if isinstance(node.body[0].value.value, str):
                    docstring_nodes.add(id(node.body[0].value))

    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
            out.append((node.lineno, node.value))
    return out


def check_cross_platform(
    project_dir: Path,
    *,
    scan_dirs: tuple[str, ...] = ("tools", "src"),
    exclude_parts: tuple[str, ...] = (".venv", "__pycache__", "tests", "node_modules", "build", ".harness"),
) -> list[HygieneFinding]:
    """Scan Python scripts for hardcoded COM ports, Windows drive paths, or unguarded win32 imports."""
    project_dir = project_dir.resolve()
    findings: list[HygieneFinding] = []
    for sub in scan_dirs:
        root = project_dir / sub
        if not root.is_dir():
            continue
        for py in sorted(root.rglob("*.py")):
            if any(part in exclude_parts for part in py.parts):
                continue
            try:
                source = py.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = source.splitlines()
            rel = py.relative_to(project_dir).as_posix()

            # 1. Unguarded win32 imports
            in_win_guard = False
            for idx, ln in enumerate(lines, start=1):
                stripped = ln.strip()
                if stripped.startswith("#"):
                    continue
                if ("sys.platform" in ln and "win32" in ln) or ("os.name" in ln and "nt" in ln):
                    in_win_guard = True
                    continue
                if in_win_guard and ln and not ln[0].isspace():
                    in_win_guard = False
                if _UNGUARDED_WIN_IMPORT_RE.match(ln) and not in_win_guard:
                    findings.append(HygieneFinding("cross-platform", rel, idx, f"unguarded win32 import: {stripped}"))

            # Skip test files for literal path/port fixtures
            if py.name.startswith("test_") or py.name.endswith("_test.py"):
                continue

            # 2. Real string literals (ignores comments and docstrings)
            for lineno, val in _ast_string_literals(source):
                raw_ln = lines[lineno - 1] if 1 <= lineno <= len(lines) else ""
                if "harness: allow-hardcode" in raw_ln or "DEFAULT_EIM_PROFILE" in raw_ln:
                    continue
                if _HARDCODED_COM_PORT_RE.match(val):
                    findings.append(
                        HygieneFinding("hardcoded-port", rel, lineno, f"hardcoded COM port literal: {val!r}")
                    )
                if _HARDCODED_WIN_DRIVE_RE.match(val):
                    findings.append(
                        HygieneFinding("hardcoded-path", rel, lineno, f"hardcoded Windows drive path: {val!r}")
                    )
    return findings


def check_agent_docs(project_dir: Path, *, max_bytes: int = _AGENT_DOC_MAX_BYTES) -> list[HygieneFinding]:
    """Check AGENTS.md / CLAUDE.md consistency, size budget, and dead file links."""
    project_dir = project_dir.resolve()
    findings: list[HygieneFinding] = []
    agents_md = project_dir / "AGENTS.md"
    claude_md = project_dir / "CLAUDE.md"
    legacy_agent = project_dir / "AGENT.md"

    if legacy_agent.is_file() and agents_md.is_file():
        findings.append(
            HygieneFinding("agent-docs", "AGENT.md", None, "duplicate AGENT.md alongside AGENTS.md; consolidate into AGENTS.md")
        )

    for doc in (agents_md, claude_md):
        if not doc.is_file():
            continue
        size = doc.stat().st_size
        rel = doc.relative_to(project_dir).as_posix()
        if size > max_bytes:
            findings.append(
                HygieneFinding(
                    "agent-docs",
                    rel,
                    None,
                    f"{rel} is {size} bytes (budget <= {max_bytes} bytes); move history/reference to docs/",
                )
            )
        text = doc.read_text(encoding="utf-8", errors="replace")
        for idx, ln in enumerate(text.splitlines(), start=1):
            for m in _MD_PATH_RE.finditer(ln):
                ref = m.group(1)
                if "/" not in ref or ref.startswith(("http", "sdkconfig", "build/", ".harness/")):
                    continue
                if "*" in ref or "<" in ref:
                    continue
                target = project_dir / ref
                if not target.exists():
                    # Also resolve C include paths under components/*/include/ or boards/*/include/
                    include_match = (
                        ref.endswith(".h")
                        and (
                            any((project_dir / "components").glob(f"*/include/{ref}"))
                            or any((project_dir / "boards").glob(f"*/include/{ref}"))
                        )
                    )
                    if not include_match:
                        findings.append(
                            HygieneFinding("dead-doc-ref", rel, idx, f"referenced path does not exist: `{ref}`")
                        )
    return findings


def clean_harness_dir(
    project_dir: Path,
    *,
    max_mb: float = 200.0,
    preserve_dirs: tuple[str, ...] = ("golden", "locks", "can-logs", "raw-can", "devices"),
    apply: bool = False,
) -> dict[str, Any]:
    """Enforce a size quota on `<project>/.harness/` by pruning oldest non-preserved files."""
    harness_dir = project_dir.resolve() / ".harness"
    if not harness_dir.is_dir():
        return {"harness_dir": str(harness_dir), "exists": False, "total_bytes": 0, "pruned": [], "freed_bytes": 0}

    max_bytes = int(max_mb * 1024 * 1024)
    preserved_set = set(preserve_dirs)
    candidates: list[tuple[float, int, Path]] = []
    total_bytes = 0

    for root_str, _dirs, files in os.walk(harness_dir):
        root_p = Path(root_str)
        rel_parts = root_p.relative_to(harness_dir).parts
        is_preserved = bool(rel_parts and rel_parts[0] in preserved_set)
        for name in files:
            fp = root_p / name
            try:
                st = fp.stat()
            except OSError:
                continue
            total_bytes += st.st_size
            if not is_preserved:
                candidates.append((st.st_mtime, st.st_size, fp))

    candidates.sort(key=lambda item: item[0])  # oldest first
    pruned: list[str] = []
    freed = 0
    remaining = total_bytes
    for _mtime, sz, fp in candidates:
        if remaining <= max_bytes:
            break
        pruned.append(fp.relative_to(harness_dir).as_posix())
        freed += sz
        remaining -= sz
        if apply:
            try:
                fp.unlink()
            except OSError:
                pass

    return {
        "harness_dir": str(harness_dir),
        "exists": True,
        "apply": apply,
        "quota_bytes": max_bytes,
        "total_bytes": total_bytes,
        "remaining_bytes": remaining,
        "pruned_count": len(pruned),
        "freed_bytes": freed,
        "pruned": pruned[:50],
    }


def run_clang_tidy(project_dir: Path, *, build_dir: Path | None = None) -> dict[str, Any]:
    """Run esp-clang `clang-tidy` against `build/compile_commands.json` if available."""
    project_dir = project_dir.resolve()
    bdir = build_dir or (project_dir / "build")
    cc_db = bdir / "compile_commands.json"
    tidy = shutil.which("clang-tidy")
    if tidy is None:
        return {"available": False, "reason": "clang-tidy not found on PATH"}
    if not cc_db.is_file():
        return {"available": False, "reason": f"missing {cc_db} (build the project first)"}

    main_dir = project_dir / "main"
    c_files = sorted(main_dir.rglob("*.c")) if main_dir.is_dir() else []
    if not c_files:
        return {"available": True, "checked": 0, "returncode": 0, "stdout": ""}

    proc = subprocess.run(
        [tidy, "-p", str(bdir), *[str(p) for p in c_files]],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    return {
        "available": True,
        "checked": len(c_files),
        "returncode": proc.returncode,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-2000:],
    }
