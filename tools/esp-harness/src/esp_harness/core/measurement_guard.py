"""Multi-step measurement guard for hardware benchmarks & A/B experiments.

Prevents silently mixing data from two firmware images or across a mid-run
reboot / crash. Between measurement steps, call ``guard.observe(status_dict)``:

  - ``uptime_us`` (or ``uptime_ms``) MUST strictly increase across observations;
    a decrease or stall indicates a reboot/crash/reflash.
  - If ``firmware_elf_sha256`` is reported (or ``require_elf_sha=True``), it MUST
    remain identical across all observations.
  - On first violation, raises ``MeasurementInterrupted`` and locks the guard in
    a failed state so subsequent steps cannot accidentally pass.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

SCHEMA = "esp-harness-measurement-guard/v1"


class MeasurementInterrupted(Exception):
    """Raised when the device restarted or changed firmware mid-measurement."""

    def __init__(self, message: str, check: dict[str, Any]) -> None:
        super().__init__(message)
        self.check = check


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _extract_uptime_us(payload: dict[str, Any]) -> int | None:
    us = payload.get("uptime_us")
    if isinstance(us, int) and not isinstance(us, bool):
        return us
    ms = payload.get("uptime_ms")
    if isinstance(ms, int) and not isinstance(ms, bool):
        return ms * 1000
    return None


class MeasurementGuard:
    def __init__(
        self,
        state: dict[str, Any] | None = None,
        *,
        require_elf_sha: bool = False,
    ) -> None:
        state = state or {}
        self.require_elf_sha = bool(state.get("require_elf_sha", require_elf_sha))
        self.baseline: dict[str, Any] | None = state.get("baseline")
        self.last: dict[str, Any] | None = state.get("last")
        self.checks: list[dict[str, Any]] = list(state.get("checks") or [])
        self.failure: dict[str, Any] | None = state.get("failure")

    def observe(self, payload: dict[str, Any], label: str | None = None) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        elf = payload.get("firmware_elf_sha256")
        uptime_us = _extract_uptime_us(payload)
        check: dict[str, Any] = {
            "label": label,
            "at": _now(),
            "firmware_elf_sha256": elf,
            "uptime_us": uptime_us,
            "firmware_version": payload.get("firmware_version"),
        }

        reason: str | None = None
        if self.failure is not None:
            reason = "guard already failed earlier: " + str(self.failure.get("reason"))
        elif uptime_us is None:
            reason = "status lacks integer uptime_us/uptime_ms; step cannot be verified"
        elif self.require_elf_sha and (not isinstance(elf, str) or not elf):
            reason = "status lacks firmware_elf_sha256; step cannot be verified"
        elif (
            self.baseline is not None
            and self.baseline.get("firmware_elf_sha256")
            and elf != self.baseline.get("firmware_elf_sha256")
        ):
            old_sha = str(self.baseline["firmware_elf_sha256"])[:12]
            new_sha = str(elf)[:12] if elf else "missing"
            reason = f"firmware changed: ELF {old_sha} -> {new_sha} (reflashed mid-run)"
        elif self.last is not None and uptime_us <= int(self.last["uptime_us"]):
            reason = (
                f"device restarted: uptime_us {self.last['uptime_us']} -> {uptime_us} "
                "(reset, crash or reflash during measurement)"
            )

        if reason is not None:
            check["ok"] = False
            check["reason"] = reason
            self.checks.append(check)
            if self.failure is None:
                self.failure = check
            raise MeasurementInterrupted(reason, check)

        check["ok"] = True
        if self.baseline is None:
            self.baseline = {
                "firmware_elf_sha256": elf,
                "uptime_us": uptime_us,
                "firmware_version": payload.get("firmware_version"),
                "at": check["at"],
                "label": label,
            }
        self.last = {"uptime_us": uptime_us, "at": check["at"], "label": label}
        self.checks.append(check)
        return check

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "require_elf_sha": self.require_elf_sha,
            "baseline": self.baseline,
            "last": self.last,
            "checks": self.checks,
            "failure": self.failure,
        }

    def summary(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "baseline": self.baseline,
            "checks": len(self.checks),
            "ok": self.failure is None and self.baseline is not None,
            "failure": self.failure,
        }


def load_guard(path: Path) -> MeasurementGuard:
    path = Path(path)
    if not path.exists():
        return MeasurementGuard()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ValueError(f"{path} is not a {SCHEMA} state file")
    return MeasurementGuard(data)


def save_guard(guard: MeasurementGuard, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(guard.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
