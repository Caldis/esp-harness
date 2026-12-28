"""Stop console windows flashing on Windows when tools run without an attached console.

Installing `hide_child_consoles()` makes subsequent `subprocess.Popen` calls in
this process pass `CREATE_NO_WINDOW` when the current process has no visible
console window and the caller did not set explicit console creation flags.
No-op on non-Windows platforms; idempotent.
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

_CONSOLE_FLAGS = ("DETACHED_PROCESS", "CREATE_NEW_CONSOLE", "CREATE_NO_WINDOW")
_patched = False


def _has_visible_console() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())  # type: ignore[attr-defined]
    except Exception:
        return True


def _own_stdin() -> int:
    try:
        fd = sys.stdin.fileno() if sys.stdin is not None else -1
        if fd >= 0:
            os.fstat(fd)
            return fd
    except (OSError, ValueError, AttributeError):
        pass
    return subprocess.DEVNULL


def adjust(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Return Popen keyword arguments with CREATE_NO_WINDOW applied."""
    flags = int(kwargs.get("creationflags", 0) or 0)
    if any(flags & getattr(subprocess, name, 0) for name in _CONSOLE_FLAGS):
        return kwargs
    adjusted = dict(kwargs)
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    adjusted["creationflags"] = flags | create_no_window
    if all(adjusted.get(name) is None for name in ("stdin", "stdout", "stderr")):
        adjusted["stdin"] = _own_stdin()
    return adjusted


def hide_child_consoles(force: bool = False) -> bool:
    """Install the Popen adjustment for this process. Returns True if active."""
    global _patched
    if os.name != "nt":
        return False
    if _patched:
        return True
    if not force and _has_visible_console():
        return False
    original = subprocess.Popen.__init__

    def _wrapped_init(self: Any, args: Any, *pos: Any, **kwargs: Any) -> Any:
        if pos:
            return original(self, args, *pos, **kwargs)
        return original(self, args, **adjust(kwargs))

    subprocess.Popen.__init__ = _wrapped_init  # type: ignore[method-assign]
    _patched = True
    return True
