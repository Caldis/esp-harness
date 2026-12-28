"""Deterministic Git source identity, build provenance, and stale-artifact checks."""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

PROVENANCE_SCHEMA = "esp-harness-build-provenance/v1"


def _is_temporary_path(raw: bytes, worktrees: list[str]) -> bool:
    name = raw.decode("utf-8", errors="replace").replace("\\", "/").rstrip("/")
    parts = Path(name).parts
    if not parts:
        return True
    if parts[0] in (".harness", "build", "managed_components", "node_modules") or parts[0].startswith("build-"):
        return True
    if len(parts) >= 2 and parts[:2] in ((".agents", "worktrees"), (".claude", "worktrees"), (".codex", "worktrees")):
        return True
    return any(name == pfx or name.startswith(pfx + "/") for pfx in worktrees)


def source_identity(root: Path | str) -> dict[str, Any]:
    """Compute a deterministic fingerprint of HEAD + tracked diff + non-temporary untracked files."""
    repo = Path(root).resolve()

    def _git(*args: str) -> bytes:
        proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, timeout=10, check=False)
        if proc.returncode != 0:
            raise ValueError("Git source identity unavailable")
        return proc.stdout

    commit = _git("rev-parse", "HEAD").decode("utf-8").strip()
    ref_proc = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        timeout=10,
        check=False,
    )
    ref = ref_proc.stdout.decode("utf-8").strip() if ref_proc.returncode == 0 else None
    diff = _git("diff", "--binary", "HEAD")
    untracked = _git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")

    worktrees: list[str] = []
    wt_proc = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"],
        cwd=str(repo),
        capture_output=True,
        timeout=10,
        check=False,
    )
    if wt_proc.returncode == 0:
        for entry in wt_proc.stdout.split(b"\0"):
            if entry.startswith(b"worktree "):
                directory = Path(entry[9:].decode("utf-8", errors="replace"))
                try:
                    rel = directory.relative_to(repo)
                except ValueError:
                    continue
                if rel.parts:
                    worktrees.append(rel.as_posix())

    hasher = hashlib.sha256(diff)
    untracked_non_temp = 0
    for raw in sorted(x for x in untracked if x):
        if _is_temporary_path(raw, worktrees):
            continue
        file_path = repo / raw.decode("utf-8", errors="replace")
        if file_path.is_file():
            untracked_non_temp += 1
            hasher.update(raw + b"\0")
            hasher.update(file_path.read_bytes())

    tags = _git("tag", "--points-at", "HEAD").decode("utf-8", errors="replace").splitlines()
    subject = _git("log", "-1", "--format=%s").decode("utf-8", errors="replace").strip()
    return {
        "commit": commit,
        "commit_prefix": commit[:12],
        "ref": ref,
        "dirty": bool(diff or untracked_non_temp > 0),
        "diff_sha256": hasher.hexdigest(),
        "tags": tags,
        "subject": subject,
    }


def write_build_manifest(
    build_dir: Path | str,
    *,
    project_dir: Path | str,
    role: str = "default",
    board: str = "",
    profile: str = "development",
    ok: bool,
    elf_path: Path | None = None,
    bin_path: Path | None = None,
) -> Path:
    """Write a build identity & failure-invalidation marker into `build_dir`."""
    bdir = Path(build_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    src: dict[str, Any] | None = None
    try:
        src = source_identity(project_dir)
    except Exception:
        src = None

    def _file_sha(p: Path | None) -> str | None:
        if p is None or not p.is_file():
            return None
        return hashlib.sha256(p.read_bytes()).hexdigest()

    record: dict[str, Any] = {
        "schema": PROVENANCE_SCHEMA,
        "ok": ok,
        "role": role,
        "board": board,
        "profile": profile,
        "completed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "elf_path": str(elf_path) if elf_path else None,
        "elf_sha256": _file_sha(elf_path),
        "bin_path": str(bin_path) if bin_path else None,
        "bin_sha256": _file_sha(bin_path),
        "source": src,
        "dev_root_override": os.environ.get("ESP_HARNESS_DEV_ROOT") or None,
    }
    out = bdir / ".esp-harness-build.json"
    out.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


def check_artifact_valid(build_dir: Path | str) -> tuple[bool, str | None, dict[str, Any] | None]:
    """Refuse flashing artifacts left behind after a failed build."""
    manifest = Path(build_dir) / ".esp-harness-build.json"
    if not manifest.is_file():
        return True, None, None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"Corrupted build manifest: {exc}", None
    if not data.get("ok"):
        return False, "Last build in this directory failed; refusing to flash stale binary", data
    return True, None, data
