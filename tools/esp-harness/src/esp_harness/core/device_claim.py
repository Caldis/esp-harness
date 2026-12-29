"""Machine-wide, cross-worktree device claim manager for shared ESP32 hardware.

All physical hardware devices (boards, bridges, HID dongles, CAN adapters) are
preemptable resources. Claims live in a machine-level directory outside any single
git worktree (`ESP_HARNESS_CLAIMS_DIR`, project-configured env var, or
`~/.esp-harness/device-claims`).

Key guarantees:
  - Standing claims issue an unguessable token (`--claim-token`) required by
    mutating device operations (`flash`, `ota`, `recover`, `console`).
  - Priority preemption: `development` claims may preempt `workbench` / background
    monitors (recording a yield event); `workbench` never preempts `development`.
  - Expired claims are reclaimed atomically with audit trail logging.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import socket
from pathlib import Path
from typing import Any

CLAIMS_SCHEMA = "esp-harness-device-claims/v1"
DEFAULT_TTL_SECONDS = 900
MAX_TTL_SECONDS = 7200

_PRIORITIES = {"background": 10, "workbench": 20, "development": 50, "emergency": 80}
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_PROCESS_TOKEN: str | None = None


class DeviceClaimError(RuntimeError):
    """Base error for device claim failures."""


class DeviceClaimMissing(DeviceClaimError):
    """Raised when an operation requires an active claim token and none is held."""


class DeviceClaimConflict(DeviceClaimError):
    """Raised when another active holder with equal or higher priority owns the device."""

    def __init__(self, message: str, *, active_claim: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.active_claim = active_claim or {}


def set_process_token(token: str | None) -> None:
    global _PROCESS_TOKEN
    _PROCESS_TOKEN = token


def current_token() -> str | None:
    return _PROCESS_TOKEN or os.environ.get("ESP_HARNESS_CLAIM_TOKEN") or None


def claims_dir(*, env_var: str = "ESP_HARNESS_CLAIMS_DIR", override: Path | str | None = None) -> Path:
    if override is not None:
        d = Path(override).expanduser().resolve()
    else:
        raw = os.environ.get(env_var, "").strip() or os.environ.get("ESP_HARNESS_CLAIMS_DIR", "").strip()
        d = Path(raw).expanduser().resolve() if raw else (Path.home() / ".esp-harness" / "device-claims")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _claim_file(device_id: str, directory: Path) -> Path:
    safe = _SAFE_ID_RE.sub("_", device_id.strip()) or "default"
    return directory / f"{safe}.lock"


def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _parse_iso(ts: str | None) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except ValueError:
        return None


def _is_expired(record: dict[str, Any], now: datetime.datetime) -> bool:
    exp = _parse_iso(record.get("expires_at"))
    return exp is not None and now >= exp


def _append_event(directory: Path, event: dict[str, Any]) -> None:
    log_path = directory / "events.jsonl"
    try:
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _redact(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k != "token"}


def _read_claim(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def list_claims(
    *,
    directory: Path | str | None = None,
    include_expired: bool = False,
) -> list[dict[str, Any]]:
    """List active (or all) claims with tokens redacted."""
    cdir = claims_dir(override=directory)
    now = _now_utc()
    out: list[dict[str, Any]] = []
    for lock_file in sorted(cdir.glob("*.lock")):
        rec = _read_claim(lock_file)
        if not rec:
            continue
        expired = _is_expired(rec, now)
        if expired and not include_expired:
            continue
        item = _redact(rec)
        item["expired"] = expired
        out.append(item)
    return out


def claim_device(
    device_id: str,
    *,
    holder: str,
    reason: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    kind: str = "development",
    method: str = "cli",
    directory: Path | str | None = None,
    preempt: bool = False,
) -> dict[str, Any]:
    """Acquire a standing claim on `device_id` and return the claim record including its token."""
    if ttl_seconds <= 0 or ttl_seconds > MAX_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be in 1..{MAX_TTL_SECONDS}")
    if kind not in _PRIORITIES:
        raise ValueError(f"Unknown claim kind {kind!r}; expected one of {sorted(_PRIORITIES)}")

    cdir = claims_dir(override=directory)
    lock_file = _claim_file(device_id, cdir)
    now = _now_utc()

    existing = _read_claim(lock_file)
    preempted_holder: str | None = None
    if existing and not _is_expired(existing, now):
        existing_prio = _PRIORITIES.get(str(existing.get("kind", "development")), 50)
        new_prio = _PRIORITIES[kind]
        if new_prio > existing_prio or (preempt and new_prio >= existing_prio):
            preempted_holder = str(existing.get("holder", ""))
        else:
            raise DeviceClaimConflict(
                f"Device '{device_id}' is claimed by {existing.get('holder')} "
                f"({existing.get('kind')}) until {existing.get('expires_at')}: {existing.get('reason')}",
                active_claim=_redact(existing),
            )

    token = secrets.token_hex(16)
    expires = now + datetime.timedelta(seconds=ttl_seconds)
    record: dict[str, Any] = {
        "schema": CLAIMS_SCHEMA,
        "device_id": device_id,
        "holder": holder,
        "reason": reason,
        "kind": kind,
        "method": method,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "claimed_at": now.isoformat(),
        "expires_at": expires.isoformat(),
        "ttl_seconds": ttl_seconds,
        "token": token,
    }
    tmp = lock_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, lock_file)

    _append_event(
        cdir,
        {
            "event": "claim",
            "at": now.isoformat(),
            "device_id": device_id,
            "holder": holder,
            "kind": kind,
            "reason": reason,
            "preempted": preempted_holder,
        },
    )
    return record


def release_device(
    device_id: str,
    *,
    token: str | None = None,
    force: bool = False,
    directory: Path | str | None = None,
) -> dict[str, Any]:
    """Release an active claim when token matches (or claim is expired / forced)."""
    cdir = claims_dir(override=directory)
    lock_file = _claim_file(device_id, cdir)
    existing = _read_claim(lock_file)
    if existing is None:
        return {"released": False, "device_id": device_id, "reason": "not_claimed"}

    now = _now_utc()
    tok = token or current_token()
    expired = _is_expired(existing, now)
    if not force and not expired and tok != existing.get("token"):
        raise DeviceClaimConflict(
            f"Cannot release '{device_id}': claim token does not match holder {existing.get('holder')}",
            active_claim=_redact(existing),
        )
    try:
        lock_file.unlink()
    except FileNotFoundError:
        pass
    _append_event(
        cdir,
        {
            "event": "release",
            "at": now.isoformat(),
            "device_id": device_id,
            "holder": existing.get("holder"),
            "forced": force,
            "expired": expired,
        },
    )
    return {"released": True, "device_id": device_id, "holder": existing.get("holder")}


def require_claim(
    device_id: str,
    *,
    token: str | None = None,
    what: str = "access device",
    directory: Path | str | None = None,
) -> dict[str, Any]:
    """Assert that the caller holds a valid, unexpired claim token for `device_id`."""
    cdir = claims_dir(override=directory)
    lock_file = _claim_file(device_id, cdir)
    existing = _read_claim(lock_file)
    now = _now_utc()
    if existing is None or _is_expired(existing, now):
        raise DeviceClaimMissing(
            f"No active claim for '{device_id}' to {what}. "
            f"Acquire one first with: esp-harness devices claim {device_id} --holder <you> --reason <why>"
        )
    tok = token or current_token()
    if not tok or tok != existing.get("token"):
        raise DeviceClaimConflict(
            f"Claim token mismatch for '{device_id}' (active holder: {existing.get('holder')}). "
            "Pass --claim-token returned by `devices claim`.",
            active_claim=_redact(existing),
        )
    return _redact(existing)


def enforce_if_claimed(
    device_ids: list[str] | tuple[str, ...],
    *,
    token: str | None = None,
    what: str = "access device",
    directory: Path | str | None = None,
) -> dict[str, Any] | None:
    """Enforce standing claims when any candidate device_id currently holds an active claim.

    Returns the matching active claim info (token redacted) when validated, or
    ``None`` when none of ``device_ids`` has an active unexpired claim. Raises
    :class:`DeviceClaimConflict` if an active claim exists and the caller does
    not supply its matching token.
    """
    cdir = claims_dir(override=directory)
    now = _now_utc()
    tok = token or current_token()
    seen: set[str] = set()
    for raw_id in device_ids:
        device_id = str(raw_id or "").strip()
        if not device_id or device_id in seen:
            continue
        seen.add(device_id)
        existing = _read_claim(_claim_file(device_id, cdir))
        if existing is None or _is_expired(existing, now):
            continue
        if not tok or tok != existing.get("token"):
            raise DeviceClaimConflict(
                f"Device '{device_id}' is claimed by {existing.get('holder')} "
                f"({existing.get('kind')}) until {existing.get('expires_at')} "
                f"and cannot {what} without matching --claim-token.",
                active_claim=_redact(existing),
            )
        return _redact(existing)
    return None
