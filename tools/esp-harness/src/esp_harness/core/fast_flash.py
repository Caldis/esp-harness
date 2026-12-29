"""Single-session atomic esptool flasher with cryptographic skip, sector-delta diff, and otadata erase.

Collapses multi-subprocess / multi-USB-reset flashing into ONE ROM serial session
with stronger TOCTOU guarantees: the exact ROM handle that answers `read_mac()`
and `detect_flash_size()` runs the stub, verifies/writes flash, and clears otadata.

Safety invariants:
  - Chip MAC and JEDEC flash capacity are verified in ROM BEFORE loading the stub or writing.
  - Optional OS PnP callback (`verify_pnp`) runs while ROM port is open, BEFORE any mutation.
  - Every image SHA-256 is re-checked against `image_sha256` before writing.
  - Small images (<= 64 KiB) use full hardware `flash_md5sum`; large images use a
    2-stage filter (head 4 KiB + tail 4 KiB fast reject, then full `flash_md5sum`).
    Never skips without full MD5 proof.
  - Sector-delta reflashing (`esptool diff_with`) enables only when >= 25% of 4 KiB
    sectors match the cached last-flashed image, always with `no_diff_verify=False`.
  - `otadata` is checked in-session via `flash_md5sum`; erased only if not all-0xFF.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

FLASH_SECTOR_SIZE = 4096
SMALL_IMAGE_MD5_THRESHOLD = 65536
DIFF_MIN_MATCH_RATIO = 0.25
DEFAULT_BAUD = 460800


class FastFlashGateError(RuntimeError):
    """Raised when ROM identity/capacity verification blocks flashing before any write."""

    def __init__(self, message: str, *, chip_facts: dict[str, Any] | None = None, log_text: str = "") -> None:
        super().__init__(message)
        self.chip_facts = chip_facts
        self.log_text = log_text


class _LineCaptureStream(io.TextIOBase):
    """Captures esptool output into a buffer and optionally streams lines live."""

    def __init__(self, on_line: Callable[[str, str], None] | None = None) -> None:
        self._buf: list[str] = []
        self._pending = ""
        self._on_line = on_line

    def write(self, text: str) -> int:
        if not text:
            return 0
        self._buf.append(text)
        if self._on_line is not None:
            self._pending += text
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                self._on_line("stdout", line.rstrip("\r"))
        return len(text)

    def flush(self) -> None:
        return None

    def finish(self) -> None:
        if self._on_line is not None and self._pending:
            self._on_line("stdout", self._pending.rstrip("\r"))
            self._pending = ""

    def getvalue(self) -> str:
        return "".join(self._buf)


def is_available() -> bool:
    """Return True when the current Python environment provides esptool v5+ cmds API."""
    try:
        import esptool.cmds as cmds  # type: ignore[import-not-found]
        return all(
            hasattr(cmds, name)
            for name in (
                "detect_chip",
                "attach_flash",
                "detect_flash_size",
                "run_stub",
                "write_flash",
                "erase_region",
                "reset_chip",
                "_set_flash_parameters",
                "_update_image_flash_params",
                "pad_to",
            )
        )
    except Exception:
        return False


def parse_flash_plan_args(args: list[str]) -> dict[str, Any]:
    """Extract validated flash settings and `(offset, rel_path)` pairs from esptool args."""
    tokens = list(args)
    if "write-flash" not in tokens:
        raise ValueError("flash_plan args missing write-flash subcommand")
    split = tokens.index("write-flash")
    global_tokens = tokens[:split]
    write_tokens = tokens[split + 1 :]

    def opt(seq: list[str], flag: str, default: str | None = None) -> str | None:
        alt = flag.replace("-", "_") if "--" in flag else flag
        for cand in (flag, alt):
            if cand in seq:
                idx = seq.index(cand)
                if idx + 1 >= len(seq):
                    raise ValueError(f"missing value for {cand}")
                return seq[idx + 1]
        return default

    chip = opt(global_tokens, "--chip", "auto")
    before = opt(global_tokens, "--before", "default-reset")
    after = opt(global_tokens, "--after", "hard-reset")
    flash_mode = opt(write_tokens, "--flash-mode", "keep")
    flash_freq = opt(write_tokens, "--flash-freq", "keep")
    flash_size = opt(write_tokens, "--flash-size", "keep")

    pairs: list[tuple[int, str]] = []
    i = 0
    while i < len(write_tokens):
        tok = write_tokens[i]
        if tok in ("--flash-mode", "--flash-freq", "--flash-size", "--flash_mode", "--flash_freq", "--flash_size"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if i + 1 >= len(write_tokens):
            raise ValueError(f"unpaired flash offset {tok}")
        offset = int(tok, 0)
        rel_path = write_tokens[i + 1]
        pairs.append((offset, rel_path))
        i += 2

    if not pairs:
        raise ValueError("flash_plan contains no (offset, file) pairs")

    return {
        "chip": chip,
        "before": before,
        "after": after,
        "flash_mode": flash_mode,
        "flash_freq": flash_freq,
        "flash_size": flash_size,
        "pairs": pairs,
    }


def load_idf_flash_plan(build_dir: str | Path) -> dict[str, Any] | None:
    """Build a `fast_flash_plan` payload from standard ESP-IDF `build/flasher_args.json`."""
    bdir = Path(build_dir).resolve()
    args_file = bdir / "flasher_args.json"
    if not args_file.is_file():
        return None
    try:
        doc = json.loads(args_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None

    raw_extra = doc.get("extra_esptool_args")
    extra: dict[str, Any] = raw_extra if isinstance(raw_extra, dict) else {}
    chip = str(extra.get("chip") or "auto")
    before = str(extra.get("before") or "default-reset").replace("_", "-")
    after = str(extra.get("after") or "hard-reset").replace("_", "-")

    write_args = [str(tok).replace("_", "-") if str(tok).startswith("--flash_") else str(tok) for tok in (doc.get("write_flash_args") or [])]
    flash_files = doc.get("flash_files")
    if not isinstance(flash_files, dict) or not flash_files:
        return None

    args: list[str] = ["--chip", chip, "--before", before, "--after", after, "write-flash", *write_args]
    image_sha256: dict[str, str] = {}
    for offset_str in sorted(flash_files.keys(), key=lambda x: int(str(x), 0)):
        rel = str(flash_files[offset_str])
        full = (bdir / rel).resolve()
        if not full.is_file():
            return None
        image_sha256[rel] = hashlib.sha256(full.read_bytes()).hexdigest()
        args.extend([str(offset_str), rel])

    return {"args": args, "image_sha256": image_sha256}


def sector_match_ratio(old_bytes: bytes, new_bytes: bytes) -> tuple[float, int, int]:
    """Compute matching 4 KiB sector ratio between previous and new images."""
    if not old_bytes or not new_bytes:
        return 0.0, 0, 0
    total = (len(new_bytes) + FLASH_SECTOR_SIZE - 1) // FLASH_SECTOR_SIZE
    old_sectors = (len(old_bytes) + FLASH_SECTOR_SIZE - 1) // FLASH_SECTOR_SIZE
    matched = 0
    for idx in range(min(total, old_sectors)):
        start = idx * FLASH_SECTOR_SIZE
        end = start + FLASH_SECTOR_SIZE
        old_chunk = old_bytes[start:end].ljust(FLASH_SECTOR_SIZE, b"\xff")
        new_chunk = new_bytes[start:end].ljust(FLASH_SECTOR_SIZE, b"\xff")
        if old_chunk == new_chunk:
            matched += 1
    return (matched / total if total else 0.0), matched, total


def _flash_size_mb(size_str: str | None) -> int | None:
    if not size_str:
        return None
    m = re.match(r"^(\d+)\s*MB$", str(size_str).strip(), re.IGNORECASE)
    return int(m.group(1)) if m else None


def _all_ff_md5(length: int) -> str:
    return hashlib.md5(b"\xff" * length).hexdigest()


def _format_mac(mac_tuple: tuple[int, ...]) -> str:
    return ":".join(f"{b:02x}" for b in mac_tuple)


def fast_flash_plan(
    *,
    port: str,
    build_dir: str | Path,
    flash_plan: dict[str, Any],
    expected_mac: str | None = None,
    expected_flash_mb: int | None = None,
    expected_chip: str | None = None,
    before_override: str | None = None,
    baud: int = DEFAULT_BAUD,
    otadata_region: tuple[int, int] | None = None,
    diff_cache_dir: str | Path | None = None,
    device_key: str | None = None,
    verify_pnp: Callable[[], None] | None = None,
    on_line: Callable[[str, str], None] | None = None,
    enable_skip: bool = True,
    enable_diff: bool = True,
) -> dict[str, Any]:
    """Execute one atomic ROM->stub flash session with full safety gates."""
    import esptool.cmds as cmds  # type: ignore[import-not-found]
    from esptool.logger import log as esptool_log  # type: ignore[import-not-found]

    t_start = time.monotonic()
    bdir = Path(build_dir).resolve()
    parsed = parse_flash_plan_args(flash_plan["args"])
    before = before_override or parsed["before"]
    image_hashes: dict[str, str] = dict(flash_plan.get("image_sha256") or {})

    loaded_images: list[tuple[int, str, bytes]] = []
    for offset, rel_path in parsed["pairs"]:
        full = (bdir / rel_path).resolve()
        if not full.is_file():
            raise ValueError(f"flash_plan image missing: {full}")
        data = full.read_bytes()
        expected_sha = image_hashes.get(rel_path)
        if expected_sha:
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha.lower() != expected_sha.lower():
                raise FastFlashGateError(
                    f"Image SHA-256 mismatch for {rel_path}: expected {expected_sha[:12]}, got {actual_sha[:12]}"
                )
        loaded_images.append((offset, rel_path, data))

    capture = _LineCaptureStream(on_line=on_line)
    prev_out = getattr(esptool_log, "_output", None)
    if hasattr(esptool_log, "set_logger"):
        pass

    esp = None
    stub = None
    chip_facts: dict[str, Any] = {}
    stats: dict[str, Any] = {
        "schema": "esp-harness-fast-flash/v1",
        "port": port,
        "baud": baud,
        "skipped": [],
        "written": [],
        "diff_used": [],
        "otadata_erased": False,
    }
    try:
        if prev_out is not None:
            esptool_log._output = capture

        esp = cmds.detect_chip(
            port=port,
            baud=115200,
            connect_mode=before,
            trace_enabled=False,
        )
        chip_name = esp.get_chip_description()
        mac_str = _format_mac(esp.read_mac())
        cmds.attach_flash(esp)
        flash_size_str = cmds.detect_flash_size(esp)
        flash_mb = _flash_size_mb(flash_size_str)

        chip_facts = {
            "ok": True,
            "port": port,
            "mac": mac_str,
            "chip": chip_name,
            "flash_size_str": flash_size_str,
            "flash_size_mb": flash_mb,
            "before": before,
        }
        stats["chip_facts"] = chip_facts

        if expected_mac and mac_str.lower() != expected_mac.lower():
            raise FastFlashGateError(
                f"Chip MAC mismatch: expected {expected_mac.lower()}, observed {mac_str.lower()}",
                chip_facts=chip_facts,
                log_text=capture.getvalue(),
            )
        if expected_flash_mb is not None and flash_mb is not None and flash_mb < expected_flash_mb:
            raise FastFlashGateError(
                f"Flash size {flash_mb}MB smaller than expected {expected_flash_mb}MB",
                chip_facts=chip_facts,
                log_text=capture.getvalue(),
            )
        if expected_chip and expected_chip.lower() not in chip_name.lower():
            raise FastFlashGateError(
                f"Chip mismatch: expected {expected_chip}, observed {chip_name}",
                chip_facts=chip_facts,
                log_text=capture.getvalue(),
            )
        if verify_pnp is not None:
            verify_pnp()

        stub = cmds.run_stub(esp)
        if baud and baud != 115200:
            stub.change_baud(baud)

        cache_root = Path(diff_cache_dir) if diff_cache_dir else None
        dev_slug = re.sub(r"[^a-zA-Z0-9_.-]+", "_", device_key or mac_str.replace(":", ""))

        for offset, rel_path, data in loaded_images:
            patched = cmds._update_image_flash_params(
                stub,
                offset,
                parsed["flash_mode"],
                parsed["flash_size"],
                parsed["flash_freq"],
                data,
            )
            padded = cmds.pad_to(patched, 4)
            target_md5 = hashlib.md5(padded).hexdigest()

            can_skip = False
            if enable_skip:
                if len(padded) <= SMALL_IMAGE_MD5_THRESHOLD:
                    dev_md5 = stub.flash_md5sum(offset, len(padded))
                    can_skip = dev_md5 == target_md5
                else:
                    head_md5 = hashlib.md5(padded[:FLASH_SECTOR_SIZE]).hexdigest()
                    tail_off = len(padded) - FLASH_SECTOR_SIZE
                    tail_md5 = hashlib.md5(padded[tail_off:]).hexdigest()
                    if (
                        stub.flash_md5sum(offset, FLASH_SECTOR_SIZE) == head_md5
                        and stub.flash_md5sum(offset + tail_off, FLASH_SECTOR_SIZE) == tail_md5
                    ):
                        dev_md5 = stub.flash_md5sum(offset, len(padded))
                        can_skip = dev_md5 == target_md5

            if can_skip:
                stats["skipped"].append({"offset": hex(offset), "path": rel_path, "bytes": len(padded)})
                continue

            diff_with_io = None
            cache_file = (
                cache_root / f"{dev_slug}-{offset:08x}.bin"
                if cache_root is not None and len(padded) > SMALL_IMAGE_MD5_THRESHOLD
                else None
            )
            if enable_diff and cache_file is not None and cache_file.is_file():
                old_bytes = cache_file.read_bytes()
                ratio, matched, total = sector_match_ratio(old_bytes, padded)
                if ratio >= DIFF_MIN_MATCH_RATIO:
                    diff_with_io = [io.BytesIO(old_bytes)]
                    stats["diff_used"].append(
                        {
                            "offset": hex(offset),
                            "path": rel_path,
                            "match_ratio": round(ratio, 3),
                            "matched_sectors": matched,
                            "total_sectors": total,
                        }
                    )

            cmds.write_flash(
                stub,
                addr_data=[(offset, io.BytesIO(padded))],
                flash_freq=parsed["flash_freq"],
                flash_mode=parsed["flash_mode"],
                flash_size=parsed["flash_size"],
                compress=True,
                diff_with=diff_with_io,
                no_diff_verify=False,
            )
            stats["written"].append({"offset": hex(offset), "path": rel_path, "bytes": len(padded)})
            if cache_file is not None:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = cache_file.with_suffix(".tmp")
                tmp_path.write_bytes(padded)
                os.replace(tmp_path, cache_file)

        if otadata_region is not None:
            ota_off, ota_len = otadata_region
            if stub.flash_md5sum(ota_off, ota_len) != _all_ff_md5(ota_len):
                cmds.erase_region(stub, ota_off, ota_len)
                if stub.flash_md5sum(ota_off, ota_len) != _all_ff_md5(ota_len):
                    raise RuntimeError("otadata erase verification failed")
                stats["otadata_erased"] = True

        cmds.reset_chip(stub, parsed["after"])
        capture.finish()
        stats["ok"] = True
        stats["elapsed_ms"] = int((time.monotonic() - t_start) * 1000)
        stats["log_text"] = capture.getvalue()
        return stats
    finally:
        if prev_out is not None:
            esptool_log._output = prev_out
        if stub is not None and getattr(stub, "_port", None) is not None:
            try:
                stub._port.close()
            except Exception:
                pass
        elif esp is not None and getattr(esp, "_port", None) is not None:
            try:
                esp._port.close()
            except Exception:
                pass
