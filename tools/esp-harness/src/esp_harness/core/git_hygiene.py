"""Mechanical, offline, config-driven Git hygiene & production delivery gate.

Works identically across Antigravity, Claude Code, Codex CLI, and human terminals:
  - Pure stdlib, offline-only (reads local git index + refs/remotes, <80 ms).
  - Role-scoped firmware input classification driven by `harness.json` `roles.*.input_paths`
    (or explicit `role_inputs` passed by a project adapter).
  - Production delivery gate blocks `--profile production` flash/OTA when:
      1) Role-scoped firmware inputs have uncommitted changes,
      2) Local branch has unpushed commits (`ahead > 0`),
      3) Local branch is behind remote (`behind > 0`), or
      4) `ESP_HARNESS_DEV_ROOT` local override points at an uncommitted/unpushed checkout.
  - Provides standard hook JSON outputs for Claude Code / Codex (`--hook-stop`,
    `--hook-session-start`) and portable PreToolUse bash guard checks.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

SCHEMA = "esp-harness-git-hygiene/v1"

WARN_CODE_DIRTY_COUNT = 12
CRITICAL_CODE_DIRTY_COUNT = 25
WARN_DIRTY_AGE_HOURS = 4.0
CRITICAL_DIRTY_AGE_HOURS = 12.0
WARN_AHEAD_COMMITS = 1
CRITICAL_AHEAD_COMMITS = 5

DEFAULT_CODE_PREFIXES: tuple[str, ...] = (
    "main/",
    "components/",
    "firmware/",
    "contracts/",
    "tools/",
    "tests/",
    "src/",
    "include/",
    "lib/",
    "web/",
    "mobile/",
    "preview/",
    "cmake/",
    "boards/",
    "plugins/",
)

DEFAULT_CODE_EXACT: frozenset[str] = frozenset(
    {
        "CMakeLists.txt",
        "sdkconfig.defaults",
        "dependencies.lock",
        "partitions.csv",
        "harness.json",
        "pyproject.toml",
        "package.json",
        "pnpm-lock.yaml",
    }
)

DEFAULT_ROLE_INPUTS: dict[str, tuple[str, ...]] = {
    "default": (
        "main/",
        "components/",
        "cmake/",
        "config/",
        "CMakeLists.txt",
        "sdkconfig.defaults",
        "dependencies.lock",
        "partitions.csv",
    ),
}

_DESTRUCTIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git_add_all", re.compile(r"\bgit\s+add\s+(-A|--all|\.(?:\s|$))")),
    ("git_force_push_main", re.compile(r"\bgit\s+push\b[^\n]*(--force|-f)\b[^\n]*\b(master|main)\b")),
    ("git_reset_hard", re.compile(r"\bgit\s+reset\s+--hard\b")),
    ("harness_venv_leak", re.compile(r"(?:\bpython[0-9.]*\s+-m\s+venv|\buv\s+venv)\s+[^\n]*\.harness/")),
)


def _run_git(root: Path, args: Sequence[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _normalize_path(raw: str) -> str:
    return raw.replace("\\", "/").lstrip("./")


def _matches_any(path: str, specs: Iterable[str]) -> bool:
    for spec in specs:
        norm = _normalize_path(spec)
        if norm.endswith("/"):
            if path.startswith(norm):
                return True
        elif path == norm or path.startswith(norm + "/"):
            return True
    return False


def _is_code_path(path: str, *, code_prefixes: Iterable[str] = DEFAULT_CODE_PREFIXES) -> bool:
    if path in DEFAULT_CODE_EXACT:
        return True
    return _matches_any(path, code_prefixes)


def _parse_porcelain_z(raw: bytes) -> list[tuple[str, str]]:
    tokens = raw.split(b"\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        text = tok.decode("utf-8", errors="replace")
        if len(text) < 4:
            i += 1
            continue
        xy = text[:2]
        path = text[3:]
        entries.append((xy, _normalize_path(path)))
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 2
        else:
            i += 1
    return entries


def _oldest_mtime_hours(root: Path, paths: Iterable[str], now: float) -> float | None:
    oldest: float | None = None
    for rel in paths:
        full = root / rel
        try:
            st = full.stat()
        except OSError:
            continue
        age_h = max(0.0, (now - st.st_mtime) / 3600.0)
        if oldest is None or age_h > oldest:
            oldest = age_h
    return round(oldest, 2) if oldest is not None else None


def _branch_divergence(root: Path, upstream_candidates: Sequence[str] | None = None) -> dict[str, Any]:
    branch_proc = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_proc.stdout.decode("utf-8", errors="replace").strip() if branch_proc.returncode == 0 else None
    head_proc = _run_git(root, ["rev-parse", "HEAD"])
    head = head_proc.stdout.decode("utf-8", errors="replace").strip() if head_proc.returncode == 0 else None

    upstream: str | None = None
    candidates = list(upstream_candidates or ("@{upstream}", "origin/master", "origin/main"))
    for cand in candidates:
        p = _run_git(root, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", cand])
        if p.returncode == 0 and p.stdout.strip():
            upstream = p.stdout.decode("utf-8", errors="replace").strip()
            break

    ahead = 0
    behind = 0
    if upstream and head:
        lr = _run_git(root, ["rev-list", "--left-right", "--count", f"{upstream}...HEAD"])
        if lr.returncode == 0:
            parts = lr.stdout.decode("utf-8", errors="replace").strip().split()
            if len(parts) == 2:
                try:
                    behind = int(parts[0])
                    ahead = int(parts[1])
                except ValueError:
                    pass
    return {
        "branch": branch,
        "head": head,
        "head_prefix": head[:12] if head else None,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
    }


def inspect_git_hygiene(
    root: Path | str,
    *,
    role_inputs: Mapping[str, Sequence[str]] | None = None,
    code_prefixes: Sequence[str] = DEFAULT_CODE_PREFIXES,
    now: float | None = None,
    schema: str = SCHEMA,
    warn_code_dirty: int = WARN_CODE_DIRTY_COUNT,
    critical_code_dirty: int = CRITICAL_CODE_DIRTY_COUNT,
    warn_age_hours: float = WARN_DIRTY_AGE_HOURS,
    critical_age_hours: float = CRITICAL_DIRTY_AGE_HOURS,
    warn_ahead: int = WARN_AHEAD_COMMITS,
    critical_ahead: int = CRITICAL_AHEAD_COMMITS,
) -> dict[str, Any]:
    """Inspect working tree dirty state, oldest dirty age, and branch sync status."""
    repo = Path(root).resolve()
    ts_now = time.time() if now is None else float(now)

    active_roles: dict[str, Sequence[str]] = (
        dict(role_inputs) if role_inputs else {k: v for k, v in DEFAULT_ROLE_INPUTS.items()}
    )

    try:
        status_proc = _run_git(repo, ["status", "--porcelain=v1", "-z"])
    except OSError as exc:
        return {
            "schema": schema,
            "ok": True,
            "available": False,
            "level": "unknown",
            "error": str(exc),
            "alerts": [],
            "banner": None,
        }

    if status_proc.returncode != 0:
        return {
            "schema": schema,
            "ok": True,
            "available": False,
            "level": "unknown",
            "error": status_proc.stderr.decode("utf-8", errors="replace").strip() or "not a git repo",
            "alerts": [],
            "banner": None,
        }

    entries = _parse_porcelain_z(status_proc.stdout)
    div = _branch_divergence(repo)

    dirty_by_role: dict[str, list[str]] = {r: [] for r in active_roles}
    firmware_dirty_set: set[str] = set()
    code_dirty: list[str] = []
    other_dirty: list[str] = []

    for _xy, path in entries:
        matched_any_role = False
        for rname, specs in active_roles.items():
            if _matches_any(path, specs):
                dirty_by_role[rname].append(path)
                firmware_dirty_set.add(path)
                matched_any_role = True
        if matched_any_role or _is_code_path(path, code_prefixes=code_prefixes):
            code_dirty.append(path)
        else:
            other_dirty.append(path)

    firmware_dirty = sorted(firmware_dirty_set)
    oldest_code_h = _oldest_mtime_hours(repo, code_dirty, ts_now)
    oldest_fw_h = _oldest_mtime_hours(repo, firmware_dirty, ts_now)

    alerts: list[str] = []
    level = "ok"

    def _raise_level(target: str) -> None:
        nonlocal level
        order = {"ok": 0, "warn": 1, "critical": 2}
        if order[target] > order[level]:
            level = target

    if len(code_dirty) >= critical_code_dirty:
        _raise_level("critical")
        alerts.append(f"{len(code_dirty)} uncommitted code files (threshold {critical_code_dirty})")
    elif len(code_dirty) >= warn_code_dirty:
        _raise_level("warn")
        alerts.append(f"{len(code_dirty)} uncommitted code files (threshold {warn_code_dirty})")

    if oldest_code_h is not None:
        if oldest_code_h >= critical_age_hours:
            _raise_level("critical")
            alerts.append(f"oldest uncommitted code edit is {oldest_code_h:.1f}h old (threshold {critical_age_hours:g}h)")
        elif oldest_code_h >= warn_age_hours:
            _raise_level("warn")
            alerts.append(f"oldest uncommitted code edit is {oldest_code_h:.1f}h old (threshold {warn_age_hours:g}h)")

    ahead = int(div["ahead"])
    behind = int(div["behind"])
    if ahead >= critical_ahead:
        _raise_level("critical")
        alerts.append(f"{ahead} unpushed local commit(s) ahead of {div['upstream']} (threshold {critical_ahead})")
    elif ahead >= warn_ahead:
        _raise_level("warn")
        alerts.append(f"{ahead} unpushed local commit(s) ahead of {div['upstream']}")

    if behind > 0:
        _raise_level("warn")
        alerts.append(f"local {div['branch']} is {behind} commit(s) behind {div['upstream']}")

    banner = None
    if alerts:
        banner = (
            f"Git hygiene alert ({level.upper()}): "
            + "; ".join(alerts)
            + " -> commit scoped files and push to remote"
        )

    out: dict[str, Any] = {
        "schema": schema,
        "ok": level == "ok",
        "available": True,
        "level": level,
        **div,
        "total_dirty_count": len(entries),
        "code_dirty_count": len(code_dirty),
        "firmware_dirty_count": len(firmware_dirty),
        "other_dirty_count": len(other_dirty),
        "oldest_code_dirty_hours": oldest_code_h,
        "oldest_firmware_dirty_hours": oldest_fw_h,
        "dirty_by_role": {r: len(v) for r, v in dirty_by_role.items()},
        "dirty_paths_by_role": {r: sorted(v)[:20] for r, v in dirty_by_role.items()},
        "code_dirty_sample": sorted(code_dirty)[:20],
        "alerts": alerts,
        "banner": banner,
    }
    return out


def _check_dev_root_override() -> list[str]:
    dev_root = os.environ.get("ESP_HARNESS_DEV_ROOT", "").strip()
    if not dev_root:
        return []
    p = Path(dev_root).expanduser().resolve()
    reasons: list[str] = []
    if not p.is_dir():
        reasons.append(f"ESP_HARNESS_DEV_ROOT points to missing directory: {p}")
        return reasons
    sub = inspect_git_hygiene(p)
    if not sub.get("available"):
        return reasons
    if sub.get("total_dirty_count", 0) > 0:
        reasons.append(
            f"ESP_HARNESS_DEV_ROOT ({p}) has {sub['total_dirty_count']} uncommitted file(s)"
        )
    if sub.get("ahead", 0) > 0:
        reasons.append(
            f"ESP_HARNESS_DEV_ROOT ({p}) has {sub['ahead']} unpushed commit(s)"
        )
    return reasons


def check_production_gate(
    root: Path | str,
    roles: Sequence[str] = ("default",),
    *,
    role_inputs: Mapping[str, Sequence[str]] | None = None,
    allow_dirty: bool = False,
    check_dev_root: bool = True,
    now: float | None = None,
    schema: str = SCHEMA,
) -> dict[str, Any]:
    """Enforce clean role-scoped firmware inputs & remote sync before production flash/OTA."""
    info = inspect_git_hygiene(root, role_inputs=role_inputs, now=now, schema=schema)
    if not info.get("available"):
        return {
            "schema": schema,
            "ok": True,
            "status": "skipped",
            "reason": info.get("error") or "git unavailable",
            "roles": list(roles),
            "hygiene": info,
        }

    blockers: list[str] = []
    scoped_dirty: list[str] = []
    for r in roles:
        paths = info["dirty_paths_by_role"].get(r)
        if paths:
            scoped_dirty.extend(paths)
            blockers.append(
                f"role '{r}' has {info['dirty_by_role'].get(r, len(paths))} uncommitted firmware input(s): "
                + ", ".join(paths[:5])
            )

    if info["ahead"] > 0:
        blockers.append(
            f"local branch '{info['branch']}' is {info['ahead']} commit(s) ahead of {info['upstream']}"
        )
    if info["behind"] > 0:
        blockers.append(
            f"local branch '{info['branch']}' is {info['behind']} commit(s) behind {info['upstream']}"
        )
    if check_dev_root:
        blockers.extend(_check_dev_root_override())

    if blockers and not allow_dirty:
        return {
            "schema": schema,
            "ok": False,
            "status": "blocked",
            "error_code": "git_dirty_production_blocked",
            "roles": list(roles),
            "blockers": blockers,
            "scoped_dirty": sorted(set(scoped_dirty))[:20],
            "remediation": (
                "Commit scoped changes (`git add <paths> && git commit -F <msg>`), sync with remote "
                "(`git pull --rebase && git push`), or pass --allow-dirty-production for local-only testing."
            ),
            "hygiene": compact_summary(info),
        }

    return {
        "schema": schema,
        "ok": True,
        "status": "override" if blockers and allow_dirty else "passed",
        "override": bool(blockers and allow_dirty),
        "roles": list(roles),
        "blockers": blockers,
        "hygiene": compact_summary(info),
    }


def compact_summary(info: dict[str, Any]) -> dict[str, Any]:
    return {
        "level": info.get("level"),
        "head_prefix": info.get("head_prefix"),
        "code_dirty_count": info.get("code_dirty_count"),
        "firmware_dirty_count": info.get("firmware_dirty_count"),
        "oldest_code_dirty_hours": info.get("oldest_code_dirty_hours"),
        "ahead": info.get("ahead"),
        "behind": info.get("behind"),
        "alerts": info.get("alerts", []),
    }


def hook_stop_output(root: Path | str, *, role_inputs: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    info = inspect_git_hygiene(root, role_inputs=role_inputs)
    if not info.get("available") or info.get("level") == "ok":
        return {"continue": True}
    return {
        "continue": True,
        "systemMessage": info["banner"],
        "hookSpecificOutput": {
            "hookEventName": "Stop",
            "additionalContext": info["banner"],
        },
    }


def hook_session_start_output(root: Path | str, *, role_inputs: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    info = inspect_git_hygiene(root, role_inputs=role_inputs)
    if not info.get("available") or info.get("level") == "ok":
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": info["banner"],
        }
    }


def check_shell_command_safety(command: str) -> tuple[bool, str | None, str | None]:
    """Portable PreToolUse guard against destructive git / `.harness/` storage mistakes."""
    for rule_id, pattern in _DESTRUCTIVE_PATTERNS:
        if pattern.search(command):
            return False, rule_id, f"Blocked by esp-harness guard ({rule_id}): {command.strip()[:120]}"
    return True, None, None
