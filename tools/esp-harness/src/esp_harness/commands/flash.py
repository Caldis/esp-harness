"""`esp-harness flash` — structured flash wrapper with git-hygiene production gate & stale-artifact protection."""
from __future__ import annotations

import argparse
import re
import time
from pathlib import Path

from esp_harness.core import board_lock, build_identity, device_claim, fast_flash, git_hygiene, hardware_registry, idf_runner
from esp_harness.core import ports as ports_mod
from esp_harness.core.config import load_config
from esp_harness.exit_codes import (
    CLAIM_BLOCKED,
    DEVICE_BUSY,
    FLASH_FAILED,
    GENERIC_ERROR,
    GIT_HYGIENE_BLOCKED,
    OK,
    PROJECT_NOT_FOUND,
)
from esp_harness.output import Output


_WROTE_RE = re.compile(r"Wrote\s+(\d+)\s+bytes", re.IGNORECASE)
_HASH_OK_RE = re.compile(r"Hash of data verified", re.IGNORECASE)
_PORT_BUSY_RE = re.compile(r"(could not open port|PermissionError|access is denied)", re.IGNORECASE)


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser("flash", help="Flash firmware with git-hygiene production gate and artifact validation.")
    p.add_argument("--project", type=Path, default=Path.cwd(), help="ESP-IDF project path (default: cwd).")
    p.add_argument("--port", default=None, help="Serial port. If omitted, resolves via hardware.local.json / auto.")
    p.add_argument("--baud", type=int, default=460800, help="Baud rate for flashing (default: 460800).")
    p.add_argument("--profile", choices=["development", "production"], default="development", help="Firmware profile.")
    p.add_argument("--role", default="default", help="Firmware role for git-hygiene scoping.")
    p.add_argument("--allow-dirty-production", action="store_true", help="Explicit local override for production gate.")
    p.add_argument("--fast", action="store_true", help="Use atomic in-process esptool v5 fast_flash (MD5 skip + sector delta).")
    p.add_argument("--claim-token", default=None, help="Claim token when target device holds an active standing claim.")
    p.add_argument("--quiet", action="store_true", help="Suppress live output.")
    add_common_flags(p)


def _resolve_port(requested: str | None, output: Output, *, project_dir: Path | None = None, board: str | None = None) -> tuple[str | None, int]:
    return ports_mod.resolve_port(requested, board=board, endpoint="flash", project_dir=project_dir, output=output)


def _prepare_tinyusb_bootloader_if_needed(
    port: str,
    *,
    output: Output,
    wait_timeout: float = 6.0,
) -> str:
    """Auto-handoff a running single-USB TinyUSB device (custom VID, tier=='unknown')
    into native Espressif ROM download mode (`0x303A`) before running esptool."""
    all_ports = ports_mod.list_all_ports()
    current = next((p for p in all_ports if p.port == port), None)
    if current is None or current.tier in ("A", "B"):
        return port

    target_serial = (current.serial_number or "").strip().lower()
    if current.vid is not None and current.pid is not None:
        output.info(
            f"custom USB device on {port} (VID=0x{current.vid:04X} PID=0x{current.pid:04X}); "
            "requesting ROM bootloader via ?bootloader..."
        )
    else:
        output.info(f"custom USB device on {port}; requesting ROM bootloader via ?bootloader...")

    triggered = False
    try:
        from esp_harness.core.console_session import ConsoleSession

        with ConsoleSession(port, baud=115200) as sess:
            resp = sess.send("?bootloader", timeout=2.0)
            triggered = resp.ok
    except Exception:
        triggered = False

    if not triggered:
        try:
            from esp_harness.core.serial_io import open_serial

            ser = open_serial(port, baud=1200, read_timeout=0.1, write_timeout=0.5, no_reset=True, settle_ms=80)
            ser.close()
        except Exception:
            pass

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        time.sleep(0.25)
        for p in ports_mod.list_all_ports():
            if p.tier != "A":
                continue
            if target_serial and (p.serial_number or "").strip().lower() == target_serial:
                return p.port
            if not target_serial:
                return p.port
    return port


def run(args: argparse.Namespace, output: Output) -> int:
    project = Path(args.project).resolve()
    cfg = load_config(project)
    if not (project / "CMakeLists.txt").is_file():
        output.failure(exit_code=PROJECT_NOT_FOUND, error=f"No CMakeLists.txt in {project}")
        return PROJECT_NOT_FOUND

    # Mechanical production delivery gate BEFORE touching any hardware or port.
    profile = str(getattr(args, "profile", "development") or "development")
    role = str(getattr(args, "role", "default") or "default")
    if profile == "production":
        role_inputs = cfg.role_input_paths() if cfg else None
        gate = git_hygiene.check_production_gate(
            project,
            [role],
            role_inputs=role_inputs or None,
            allow_dirty=bool(getattr(args, "allow_dirty_production", False)),
        )
        if not gate["ok"]:
            output.failure(
                exit_code=GIT_HYGIENE_BLOCKED,
                error="; ".join(gate.get("blockers", [])) or "Production flash blocked by git hygiene",
                details=gate,
            )
            return GIT_HYGIENE_BLOCKED

    # Refuse flashing stale binaries left behind after a failed build.
    valid_art, art_err, _ = build_identity.check_artifact_valid(project / "build")
    if not valid_art:
        output.failure(exit_code=FLASH_FAILED, error=art_err or "Stale/invalid build artifact")
        return FLASH_FAILED

    port_override = getattr(args, "port", None)
    if not port_override and cfg and cfg.port:
        port_override = cfg.port

    port, code = _resolve_port(port_override, output, project_dir=project, board=cfg.board if cfg else None)
    if port is None:
        return code

    claim_ids = [x for x in (cfg.board if cfg else None, port) if x]
    try:
        device_claim.enforce_if_claimed(
            claim_ids,
            token=getattr(args, "claim_token", None),
            what=f"flash {project.name}",
        )
    except device_claim.DeviceClaimConflict as exc:
        output.failure(exit_code=CLAIM_BLOCKED, error=str(exc), details={"active_claim": exc.active_claim})
        return CLAIM_BLOCKED

    port = _prepare_tinyusb_bootloader_if_needed(port, output=output)

    use_fast = bool(getattr(args, "fast", False))
    if use_fast:
        if not fast_flash.is_available():
            output.failure(
                exit_code=FLASH_FAILED,
                error="`--fast` requires esptool v5+. Install with: pip install 'esp-harness[flash]'",
                details={"port": port, "project": str(project)},
            )
            return FLASH_FAILED
        plan = fast_flash.load_idf_flash_plan(project / "build")
        if plan is None:
            output.failure(
                exit_code=FLASH_FAILED,
                error=f"Cannot build fast_flash plan from {project / 'build' / 'flasher_args.json'}. Run `esp-harness build` first.",
                details={"port": port, "project": str(project)},
            )
            return FLASH_FAILED
        expected_mac: str | None = None
        expected_flash_mb: int | None = None
        for b in hardware_registry.list_bindings(project):
            if b.board == (cfg.board if cfg else "") or b.port == port:
                expected_mac = b.mac or None
                expected_flash_mb = b.flash_size_mb
                break
        live_print = (not args.quiet) and (not output.json_mode)
        try:
            with board_lock.board_lock(port, purpose="flash:fast", root=project):
                res = fast_flash.fast_flash_plan(
                    port=port,
                    build_dir=project / "build",
                    flash_plan=plan,
                    expected_mac=expected_mac,
                    expected_flash_mb=expected_flash_mb,
                    baud=args.baud,
                    diff_cache_dir=project / ".harness" / "flash-cache",
                    on_line=(lambda _s, ln: print(ln)) if live_print else None,
                )
        except (board_lock.BoardBusy, board_lock.BoardReserved) as exc:
            output.failure(exit_code=DEVICE_BUSY, error=str(exc), details={"port": port})
            return DEVICE_BUSY
        except fast_flash.FastFlashGateError as exc:
            output.failure(exit_code=FLASH_FAILED, error=str(exc), details={"chip_facts": exc.chip_facts})
            return FLASH_FAILED
        except Exception as exc:
            output.failure(exit_code=FLASH_FAILED, error=f"fast_flash failed: {exc}", details={"port": port})
            return FLASH_FAILED

        written_bytes = sum(int(x.get("bytes", 0)) for x in res.get("written", []))
        skipped_bytes = sum(int(x.get("bytes", 0)) for x in res.get("skipped", []))
        payload = {
            "mode": "fast_flash",
            "elapsed_ms": res.get("elapsed_ms", 0),
            "project": str(project),
            "port": port,
            "baud": args.baud,
            "profile": profile,
            "wrote_bytes": written_bytes,
            "skipped_bytes": skipped_bytes,
            "verified": True,
            "chip_facts": res.get("chip_facts"),
            "written": res.get("written", []),
            "skipped": res.get("skipped", []),
            "diff_used": res.get("diff_used", []),
        }
        output.success(
            payload,
            human=f"fast-flashed {written_bytes:,}B (skipped {skipped_bytes:,}B) to {port} in {payload['elapsed_ms']/1000:.1f}s",
        )
        return OK

    output.info(f"flashing {project} -> {port} @ {args.baud} ({profile})")

    live_print = (not args.quiet) and (not output.json_mode)
    started = time.monotonic()
    captured: list[str] = []

    def on_line(line: str) -> None:
        captured.append(line)
        if live_print:
            print(line)

    try:
        with board_lock.board_lock(port, purpose="flash", root=project):
            returncode, all_lines = idf_runner.run_idf_streaming(
                ["-p", port, "-b", str(args.baud), "flash"],
                project_dir=project,
                on_line=on_line,
            )
    except (board_lock.BoardBusy, board_lock.BoardReserved) as exc:
        output.failure(exit_code=DEVICE_BUSY, error=str(exc), details={"port": port})
        return DEVICE_BUSY
    except idf_runner.EnvError as e:
        output.failure(exit_code=100, error=str(e))
        return 100

    elapsed_ms = int((time.monotonic() - started) * 1000)
    full_text = "\n".join(all_lines)
    wrote_bytes = sum(int(m.group(1)) for m in _WROTE_RE.finditer(full_text))
    verified = bool(_HASH_OK_RE.search(full_text))

    if "MSys/Mingw is no longer supported" in full_text:
        output.failure(
            exit_code=100,
            error="idf.py refused to flash inside MSys/Mingw (common with Git Bash on Windows).",
            details={
                "elapsed_ms": elapsed_ms,
                "project": str(project),
                "port": port,
                "trigger": "MSys/Mingw is no longer supported",
                "wrote_bytes": wrote_bytes,
            },
        )
        return 100
    if returncode == 0 and wrote_bytes == 0:
        output.failure(
            exit_code=GENERIC_ERROR,
            error="flash returned 0 but no bytes were written — likely an environment-detection short-circuit.",
            details={"elapsed_ms": elapsed_ms, "project": str(project), "port": port, "wrote_bytes": 0},
        )
        return GENERIC_ERROR

    if returncode == 0:
        payload = {
            "elapsed_ms": elapsed_ms,
            "project": str(project),
            "port": port,
            "baud": args.baud,
            "profile": profile,
            "wrote_bytes": wrote_bytes,
            "verified": verified,
        }
        gh = git_hygiene.inspect_git_hygiene(project, role_inputs=(cfg.role_input_paths() if cfg else None) or None)
        if gh.get("available") and gh.get("level") != "ok":
            payload["git_hygiene"] = git_hygiene.compact_summary(gh)
        output.success(
            payload,
            human=f"flashed {wrote_bytes:,} bytes to {port} in {elapsed_ms/1000:.1f}s (verified: {verified})",
        )
        return OK

    if _PORT_BUSY_RE.search(full_text):
        output.failure(
            exit_code=DEVICE_BUSY,
            error=f"Port {port} busy or access denied.",
            details={"port": port, "elapsed_ms": elapsed_ms, "returncode": returncode},
        )
        return DEVICE_BUSY

    output.failure(
        exit_code=FLASH_FAILED,
        error=f"flash failed (exit {returncode}) after {elapsed_ms/1000:.1f}s",
        details={"port": port, "baud": args.baud, "elapsed_ms": elapsed_ms, "returncode": returncode, "tail": all_lines[-30:]},
    )
    return FLASH_FAILED
