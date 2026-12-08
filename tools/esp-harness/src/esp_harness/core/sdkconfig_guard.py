"""sdkconfig fragment guard + build provenance record.

Prevents stale `sdkconfig` options from surviving after a `sdkconfig.defaults`
fragment is edited or removed, and writes a structured `.harness/build-provenance.json`
manifest tying each built ELF/BIN artifact to its git commit, dirty state, and
SHA-256 digest.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

STAMP_SUFFIX = ".fragments"
PROVENANCE_SCHEMA = "esp-harness-build-provenance/v1"


def fingerprint_of(defaults: str | Path | list[Path]) -> str:
    """Hash one or more `sdkconfig.defaults` fragment files (newline-normalised)."""
    if isinstance(defaults, list):
        paths = defaults
    else:
        paths = [Path(p) for p in str(defaults).split(";") if p.strip()]
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
        except OSError:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def ensure_sdkconfig_matches(sdkconfig: Path, defaults: str | Path | list[Path]) -> bool:
    """Drop `sdkconfig` when the defaults fragments changed since the last build.

    Returns True if an existing `sdkconfig` was unlinked so IDF regenerates it.
    """
    sdkconfig = Path(sdkconfig)
    stamp = sdkconfig.with_name(sdkconfig.name + STAMP_SUFFIX)
    digest = fingerprint_of(defaults)
    previous = stamp.read_text(encoding="utf-8").strip() if stamp.is_file() else None
    if previous == digest:
        return False
    dropped = sdkconfig.is_file()
    if dropped:
        sdkconfig.unlink()
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(digest + "\n", encoding="utf-8")
    return dropped


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_info(project_dir: Path) -> tuple[str, bool]:
    sha = "unknown"
    dirty = False
    try:
        r = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            sha = r.stdout.strip()
        s = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if s.returncode == 0:
            dirty = bool(s.stdout.strip())
    except Exception:
        pass
    return sha, dirty


def write_build_provenance(
    project_dir: Path,
    *,
    elf_path: Path | None = None,
    bin_path: Path | None = None,
    target: str = "",
) -> Path:
    """Write `.harness/build-provenance.json` recording build identity & digests."""
    project_dir = project_dir.resolve()
    sha, dirty = _git_info(project_dir)
    record: dict[str, Any] = {
        "schema": PROVENANCE_SCHEMA,
        "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "git_sha": sha,
        "git_dirty": dirty,
        "target": target,
    }
    if elf_path and elf_path.is_file():
        record["elf"] = str(elf_path)
        record["elf_sha256"] = _sha256_file(elf_path)
    if bin_path and bin_path.is_file():
        record["bin"] = str(bin_path)
        record["bin_sha256"] = _sha256_file(bin_path)
        record["bin_bytes"] = bin_path.stat().st_size

    out_path = project_dir / ".harness" / "build-provenance.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out_path
