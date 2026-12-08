"""Cross-platform OS-level exclusive board/port lock.

Serialises access to physical ESP32 hardware across processes, git worktrees,
and threads within the same process:
  - Windows: `msvcrt.locking(fd, LK_NBLCK, 1)` on byte 0
  - POSIX:   `fcntl.flock(fd, LOCK_EX | LOCK_NB)`

When a holder crashes or is killed, the OS closes its file descriptor and
releases the lock automatically — no fragile PID-file stale-lock heuristics.
Within a process, reentrancy is keyed by `(lock_path, thread_ident)` so
nested calls on the same thread succeed while other threads genuinely wait.
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import re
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
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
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
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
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


@contextlib.contextmanager
def board_lock(
    label: str = "default",
    *,
    purpose: str = "",
    root: Path | None = None,
    timeout: float = 0.0,
    poll_interval: float = 0.05,
) -> Iterator[Path]:
    """Acquire an exclusive OS + cross-thread lock for `label` (e.g. 'COM9' or 'gauge')."""
    base = main_worktree_root(root)
    lock_dir = base / ".harness" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe = _sanitize_label(label)
    lock_path = (lock_dir / f"{safe}.lock").resolve()
    info_path = lock_dir / f"{safe}.lock.json"

    tid = threading.get_ident()
    deadline = time.monotonic() + max(0.0, timeout)

    # In-process thread serialization + same-thread reentrancy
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
                    f"Board '{label}' is busy in another thread",
                    lock_info=_read_holder_info(info_path),
                )
            _state_cond.wait(timeout=min(poll_interval, remaining))

    if reentrant:
        try:
            yield lock_path
        finally:
            with _state_cond:
                owner_tid, depth = _held_by_path[lock_path]
                _held_by_path[lock_path] = (owner_tid, depth - 1)
        return

    fd: int | None = None
    acquired = False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
        if sys.platform == "win32" and os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")

        while True:
            if _os_try_lock(fd):
                acquired = True
                break
            if time.monotonic() >= deadline:
                raise BoardBusy(
                    f"Board '{label}' is locked by another process",
                    lock_info=_read_holder_info(info_path),
                )
            time.sleep(poll_interval)

        meta = {
            "label": label,
            "purpose": purpose,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "acquired_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        try:
            info_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass

        yield lock_path
    finally:
        if fd is not None:
            if acquired:
                _os_unlock(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        with _state_cond:
            _held_by_path.pop(lock_path, None)
            _state_cond.notify_all()


def lock_status(label: str = "default", *, root: Path | None = None) -> dict[str, Any]:
    """Probe whether `label` is currently locked by another process/thread."""
    base = main_worktree_root(root)
    lock_dir = base / ".harness" / "locks"
    safe = _sanitize_label(label)
    info_path = lock_dir / f"{safe}.lock.json"
    try:
        with board_lock(label, purpose="probe", root=root, timeout=0.0):
            return {"label": label, "locked": False, "last_holder": _read_holder_info(info_path)}
    except BoardBusy as busy:
        return {"label": label, "locked": True, "holder": busy.lock_info}
