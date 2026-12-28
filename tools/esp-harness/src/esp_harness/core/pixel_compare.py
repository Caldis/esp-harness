"""Offline pixel-for-pixel comparison of image files, directories, or SHA-256 manifests.

Each side may be:
  - a directory (recursively globbed for `.png`, `.ppm`, `.bmp`),
  - a single image file, or
  - a `*.pix.json` manifest (`{relpath: sha256}`).

Pillow is imported lazily ONLY when two files have differing SHA-256 digests and
require decoded RGBA byte-level inspection, keeping the microkernel zero-Pillow
for headless projects and fast hash-identical checks.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

COMPARE_SCHEMA = "esp-harness-pixel-compare/v1"
IMAGE_SUFFIXES = (".png", ".ppm", ".bmp")


def _is_manifest(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() == ".json"


def _load_manifest(path: Path) -> dict[str, dict[str, Any]]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not all(isinstance(v, str) for v in manifest.values()):
        raise ValueError(f"{path}: not a {{relpath: sha256}} manifest")
    return {relpath: {"sha256": sha256, "path": None} for relpath, sha256 in manifest.items()}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_side(spec: str | Path) -> dict[str, Any]:
    path = Path(spec).resolve()
    if not path.exists():
        raise ValueError(f"not found: {path}")
    if _is_manifest(path):
        return {"kind": "manifest", "root": str(path), "single_file": False, "entries": _load_manifest(path)}
    if path.is_file():
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            raise ValueError(f"{path}: not a *.pix.json manifest or a {'/'.join(IMAGE_SUFFIXES)} image")
        return {
            "kind": "files",
            "root": str(path),
            "single_file": True,
            "entries": {path.name: {"sha256": _sha256(path), "path": path}},
        }
    files = sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)
    if not files:
        raise ValueError(f"{path}: no {'/'.join(IMAGE_SUFFIXES)} files found")
    return {
        "kind": "files",
        "root": str(path),
        "single_file": False,
        "entries": {p.relative_to(path).as_posix(): {"sha256": _sha256(p), "path": p} for p in files},
    }


def _pixel_diff(before_path: Path, after_path: Path) -> dict[str, Any]:
    try:
        from PIL import Image, ImageChops  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "Pillow is required for decoded pixel diffing. Install with: pip install 'esp-harness[display]'"
        ) from exc

    with Image.open(before_path) as raw_before, Image.open(after_path) as raw_after:
        before = raw_before.convert("RGBA")
        after = raw_after.convert("RGBA")
        if before.size != after.size:
            return {
                "comparable": False,
                "reason": f"size differs: {before.size[0]}x{before.size[1]} vs {after.size[0]}x{after.size[1]}",
                "different_pixels": None,
                "total_pixels": None,
                "max_channel_delta": None,
            }
        diff = ImageChops.difference(before, after)
        bands = diff.split()
        combined = bands[0]
        for band in bands[1:]:
            combined = ImageChops.lighter(combined, band)
        histogram = combined.histogram()
        total_pixels = before.size[0] * before.size[1]
        identical_pixels = histogram[0]
        return {
            "comparable": True,
            "different_pixels": total_pixels - identical_pixels,
            "total_pixels": total_pixels,
            "max_channel_delta": combined.getextrema()[1],
        }


def write_manifest(directory: str | Path, out_path: str | Path) -> dict[str, str]:
    """Build a `{relpath: sha256}` manifest for all images under `directory`."""
    root = Path(directory).resolve()
    files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)
    manifest = {p.relative_to(root).as_posix(): _sha256(p) for p in files}
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def compare_pixels(
    before_spec: str | Path,
    after_spec: str | Path,
    *,
    schema: str = COMPARE_SCHEMA,
) -> dict[str, Any]:
    """Compare two image sets, files, or manifests and return a structured report."""
    before = _load_side(before_spec)
    after = _load_side(after_spec)
    if before["single_file"] and after["single_file"]:
        (before_key, _) = next(iter(before["entries"].items()))
        (_, after_entry) = next(iter(after["entries"].items()))
        after["entries"] = {before_key: after_entry}

    before_keys = set(before["entries"])
    after_keys = set(after["entries"])
    common = sorted(before_keys & after_keys)
    missing_in_after = sorted(before_keys - after_keys)
    missing_in_before = sorted(after_keys - before_keys)
    rows: list[dict[str, Any]] = []
    different = 0

    for relpath in common:
        b = before["entries"][relpath]
        a = after["entries"][relpath]
        row: dict[str, Any] = {
            "path": relpath,
            "before_sha256": b["sha256"],
            "after_sha256": a["sha256"],
        }
        if b["sha256"] == a["sha256"]:
            row.update(status="identical", different_pixels=0, total_pixels=None, max_channel_delta=0)
        elif b["path"] is None or a["path"] is None:
            row.update(
                status="not_comparable",
                reason="hash differs and at least one side is a sha256-only manifest; no bytes to decode",
                different_pixels=None,
                total_pixels=None,
                max_channel_delta=None,
            )
            different += 1
        else:
            diff = _pixel_diff(b["path"], a["path"])
            status = (
                "identical"
                if diff["comparable"] and diff["different_pixels"] == 0
                else ("different" if diff["comparable"] else "not_comparable")
            )
            row.update(status=status, **diff)
            if status != "identical":
                different += 1
        rows.append(row)

    for relpath in missing_in_after:
        rows.append(
            {
                "path": relpath,
                "status": "missing_in_after",
                "before_sha256": before["entries"][relpath]["sha256"],
                "after_sha256": None,
                "different_pixels": None,
                "total_pixels": None,
                "max_channel_delta": None,
            }
        )
        different += 1

    for relpath in missing_in_before:
        rows.append(
            {
                "path": relpath,
                "status": "missing_in_before",
                "before_sha256": None,
                "after_sha256": after["entries"][relpath]["sha256"],
                "different_pixels": None,
                "total_pixels": None,
                "max_channel_delta": None,
            }
        )
        different += 1

    rows.sort(key=lambda r: r["path"])
    return {
        "schema": schema,
        "ok": different == 0,
        "before": {"kind": before["kind"], "root": before["root"]},
        "after": {"kind": after["kind"], "root": after["root"]},
        "compared": len(common),
        "different": different,
        "missing_in_after": missing_in_after,
        "missing_in_before": missing_in_before,
        "rows": rows,
    }
