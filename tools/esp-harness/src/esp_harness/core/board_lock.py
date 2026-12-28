"""Cross-platform OS-level exclusive board/port lock with optional TTL leases.

Serialises access to physical ESP32 hardware across processes, git worktrees,
and threads within the same process:
  - Windows: `msvcrt.locking(fd, LK_NBLCK, 1)` on byte 0
  - POSIX:   `fcntl.flock(fd, LOCK_EX | LOCK_NB)`

Supports both:
  1. Single-operation `with board_lock(label, ...):` (OS releases automatically on crash)
  2. Multi-step TTL leases (`hold_lease` / `release_lease` / `lease_status`): an explicit
     expired or mismatched lease fails closed (`BoardReserved`) and never silently falls back.
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class BoardBusy(RuntimeError):
    """Raised when the requested board/port lock is held by another holder."""

    def __init__(self, message: str, *, lock_info: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.lock_info = lock_info or {}


class BoardReserved(BoardBusy):
    """Raised when an explicit lease is expired, mismatched, or conflicts with an active lease."""


def main_worktree_root(start_dir: Path | None = None) -> Path:
    """Resolve the shared main git worktree root so linked worktrees share one lock."""
    cwd = (start_dir or Path.cwd()).resolve()
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common = Path(proc.stdout.strip())
            if common.name == ".git":
                return common.parent
    except Exception:
        pass
    return cwd


def _sanitize_label(label: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", label.strip())
    return clean or "default"


def _os_try_lock(fd: int) -> bool:
    if sys.platform == "win32":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            return True
        except OSError:
            return False
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def _os_unlock(fd: int) -> None:
    if sys.platform == "win32":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        except OSError:
            pass
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


_state_cond = threading.Condition()
_held_by_path: dict[Path, tuple[int, int]] = {}  # lock_path -> (thread_ident, depth)


def _read_holder_info(info_path: Path) -> dict[str, Any]:
    if not info_path.is_file():
        return {}
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _lease_path(label: str, root: Path | None = None) -> Path:
    base = main_worktree_root(root)
    return base / ".harness" / f"board-{_sanitize_label(label)}.lease.json"


def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _lease_expired(info: dict[str, Any], now: datetime.datetime) -> bool:
    exp = info.get("expires_at")
    if not exp:
        return True
    try:
        dt = datetime.datetime.fromisoformat(str(exp))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return now >= dt
    except ValueError:
        return True


def hold_lease(
    label: str = "default",
    *,
    holder: str,
    purpose: str = "",
    ttl_seconds: int = 300,
    root: Path | None = None,
) -> dict[str, Any]:
    """Create a bounded TTL lease for multi-step board workflows."""
    if ttl_seconds <= 0 or ttl_seconds > 3600:
        raise ValueError("ttl_seconds must be in 1..3600")
    lp = _lease_path(label, root)
    lp.parent.mkdir(parents=True, exist_ok=True)
    now = _now_utc()

    existing = _read_holder_info(lp)
    if existing and not _lease_expired(existing, now):
        raise BoardReserved(
            f"Board '{label}' lease is already held by {existing.get('holder')} until {existing.get('expires_at')}",
            lock_info={k: v for k, v in existing.items() if k != "lease_id"},
        )

    lease_id = secrets.token_hex(12)
    expires = now + datetime.timedelta(seconds=ttl_seconds)
    record: dict[str, Any] = {
        "label": label,
        "lease_id": lease_id,
        "holder": holder,
        "purpose": purpose,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "acquired_at": now.isoformat(),
        "expires_at": expires.isoformat(),
        "ttl_seconds": ttl_seconds,
    }
    tmp = lp.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, lp)
    return record


def lease_status(label: str = "default", *, root: Path | None = None) -> dict[str, Any]:
    lp = _lease_path(label, root)
    info = _read_holder_info(lp)
    if not info:
        return {"label": label, "active": False, "holder": None}
    expired = _lease_expired(info, _now_utc())
    return {
        "label": label,
        "active": not expired,
        "expired": expired,
        "holder": {k: v for k, v in info.items() if k != "lease_id"},
    }


def release_lease(label: str = "default", *, lease_id: str | None = None, force: bool = False, root: Path | None = None) -> bool:
    lp = _lease_path(label, root)
    info = _read_holder_info(lp)
    if not info:
        return False
    if not force and not _lease_expired(info, _now_utc()) and lease_id != info.get("lease_id"):
        raise BoardReserved(f"Lease ID mismatch when releasing board '{label}'")
    try:
        lp.unlink()
    except FileNotFoundError:
        pass
    return True


def _validate_lease(label: str, lease_id: str | None, root: Path | None) -> None:
    lp = _lease_path(label, root)
    info = _read_holder_info(lp)
    now = _now_utc()
    if lease_id is not None:
        if not info or _lease_expired(info, now):
            raise BoardReserved(f"Explicit lease for '{label}' is expired or missing; refusing fallback")
        if info.get("lease_id") != lease_id:
            raise BoardReserved(f"Explicit lease ID does not match active holder for '{label}'")
        return
    if info and not _lease_expired(info, now):
        raise BoardReserved(
            f"Board '{label}' has an active lease held by {info.get('holder')} until {info.get('expires_at')}",
            lock_info={k: v for k, v in info.items() if k != "lease_id"},
        )


@contextlib.contextmanager
def board_lock(
    label: str = "default",
    *,
    purpose: str = "",
    root: Path | None = None,
    timeout: float = 0.0,
    poll_interval: float = 0.05,
    lease_id: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Acquire an exclusive OS-level lock for `label` under `<main_root>/.harness/`."""
    _validate_lease(label, lease_id, root)
    base = main_worktree_root(root)
    lock_dir = base / ".harness"
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe = _sanitize_label(label)
    lock_path = (lock_dir / f"board-{safe}.lock").resolve()
    info_path = lock_dir / f"board-{safe}.lock.json"

    tid = threading.get_ident()
    deadline = time.monotonic() + max(0.0, timeout)

    with _state_cond:
        while True:
            owner = _held_by_path.get(lock_path)
            if owner is None:
                _held_by_path[lock_path] = (tid, 1)
                reentrant = False
                break
            if owner[0] == tid:
                _held_by_path[lock_path] = (tid, owner[1] + 1)
                reentrant = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BoardBusy(
                    f"Board '{label}' is busy in another thread of this process",
                    lock_info=_read_holder_info(info_path),
                )
            _state_cond.wait(timeout=min(poll_interval, remaining))

    if reentrant:
        try:
            yield _read_holder_info(info_path)
        finally:
            with _state_cond:
                owner = _held_by_path.get(lock_path)
                if owner is not None and owner[0] == tid:
                    if owner[1] <= 1:
                        _held_by_path.pop(lock_path, None)
                    else:
                        _held_by_path[lock_path] = (tid, owner[1] - 1)
                    _state_cond.notify_all()
        return

    fd: int | None = None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        if sys.platform == "win32":
            os.lseek(fd, 0, os.SEEK_SET)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
        while not _os_try_lock(fd):
            if time.monotonic() >= deadline:
                holder = _read_holder_info(info_path)
                raise BoardBusy(
                    f"Board '{label}' is locked by another process (pid={holder.get('pid', '?')})",
                    lock_info=holder,
                )
            time.sleep(poll_interval)

        meta = {
            "label": label,
            "purpose": purpose,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "acquired_at": _now_utc().isoformat(),
            "lock_path": str(lock_path),
            "lease_id_present": lease_id is not None,
        }
        try:
            info_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError:
            pass

        yield meta
    finally:
        if fd is not None:
            _os_unlock(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        with _state_cond:
            _held_by_path.pop(lock_path, None)
            _state_cond.notify_all()


def lock_status(label: str = "default", *, root: Path | None = None) -> dict[str, Any]:
    """Probe whether `label` is currently locked without holding it."""
    base = main_worktree_root(root)
    safe = _sanitize_label(label)
    lock_path = (base / ".harness" / f"board-{safe}.lock").resolve()
    info_path = base / ".harness" / f"board-{safe}.lock.json"

    with _state_cond:
        in_proc = lock_path in _held_by_path

    if in_proc:
        return {"label": label, "locked": True, "holder": _read_holder_info(info_path), "lease": lease_status(label, root=root)}
    if not lock_path.is_file():
        return {"label": label, "locked": False, "holder": None, "lease": lease_status(label, root=root)}

    fd = os.open(str(lock_path), os.O_RDWR)
    try:
        if _os_try_lock(fd):
            _os_unlock(fd)
            return {"label": label, "locked": False, "holder": None, "lease": lease_status(label, root=root)}
        return {"label": label, "locked": True, "holder": _read_holder_info(info_path), "lease": lease_status(label, root=root)}
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
