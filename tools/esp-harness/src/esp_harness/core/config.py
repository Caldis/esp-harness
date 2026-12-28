"""harness.json config loader — single source of truth for v1 & v2 projects.

Supports both:
  - v1 (legacy display-default single-board projects such as esp32-agent-dashboard)
  - v2 (`schema: "esp-harness-project/v2"`): business-agnostic microkernel config
    supporting `profile` (`headless` | `display` | `multi-role`), explicit
    `capabilities` / `plugins`, multi-role `roles` (`cmake_dir`, `boards`,
    `profiles`, `input_paths`), pluggable `verify` specs, `git_hygiene` rules,
    multi-endpoint `endpoints`, and `harness_min_version` pinning.

N-1 compatibility: loading a v1 `harness.json` transparently populates v2
equivalents in memory without mutating the file until `esp-harness upgrade --apply`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_FILENAME = "harness.json"
SCHEMA_V2 = "esp-harness-project/v2"
PLUGIN_API_VERSION = 1
MAX_WALK_UP = 10

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")


def parse_semver(version: str) -> tuple[int, int, int]:
    """Extract numeric (major, minor, patch) tuple from a semver-like string."""
    m = _SEMVER_RE.match(str(version or "").strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def version_satisfies(current: str, minimum: str) -> bool:
    """Return True when `current` >= `minimum` under numeric semver ordering."""
    if not minimum:
        return True
    return parse_semver(current) >= parse_semver(minimum)


@dataclass
class RoleConfig:
    """One buildable firmware role inside a single-role or multi-role project."""

    name: str
    cmake_dir: str = "."
    boards: list[str] = field(default_factory=list)
    profiles: list[str] = field(default_factory=lambda: ["development", "production"])
    capabilities: list[str] = field(default_factory=list)
    input_paths: list[str] = field(default_factory=list)
    verify: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "cmake_dir": self.cmake_dir,
            "boards": list(self.boards),
            "profiles": list(self.profiles),
            "capabilities": list(self.capabilities),
        }
        if self.input_paths:
            out["input_paths"] = list(self.input_paths)
        if self.verify:
            out["verify"] = dict(self.verify)
        return out

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "RoleConfig":
        return cls(
            name=name,
            cmake_dir=str(raw.get("cmake_dir", ".")),
            boards=[str(b) for b in raw.get("boards", []) if b],
            profiles=[str(p) for p in raw.get("profiles", ["development", "production"]) if p],
            capabilities=[str(c) for c in raw.get("capabilities", []) if c],
            input_paths=[str(p) for p in raw.get("input_paths", []) if p],
            verify=dict(raw.get("verify", {})) if isinstance(raw.get("verify"), dict) else {},
        )


def _infer_legacy_capabilities(modules: dict[str, bool], profile: str) -> list[str]:
    caps: list[str] = []
    if profile == "display" or modules.get("scenes") or modules.get("toast") or modules.get("sim"):
        caps.append("display-lvgl")
    if modules.get("usb-hid"):
        caps.append("usb-hid")
    if modules.get("can-bus"):
        caps.append("can-bus")
    if profile == "display":
        # Legacy v1 projects expected audio and bench to remain reachable unless opted out.
        caps.extend(["audio", "bench-perf"])
    return list(dict.fromkeys(caps))


@dataclass
class HarnessConfig:
    name: str
    version: str
    board: str
    port: str
    modules: dict[str, bool]
    agent_bootstrap: str
    agent_verify: str
    agent_cycle: list[str]
    config_path: Path  # directory containing harness.json
    screen_size: int = 480
    # v2 business-agnostic fields
    schema: str = SCHEMA_V2
    profile: str = "display"  # "headless" | "display" | "multi-role"
    harness_min_version: str = ""
    plugin_api: int = PLUGIN_API_VERSION
    capabilities: list[str] = field(default_factory=list)
    plugins: list[str] = field(default_factory=list)
    roles: dict[str, RoleConfig] = field(default_factory=dict)
    verify: dict[str, Any] = field(default_factory=dict)
    endpoints: dict[str, Any] = field(default_factory=dict)
    git_hygiene: dict[str, Any] = field(default_factory=dict)
    artifacts_dir: str = ".harness"
    claims_dir_env: str = ""
    is_legacy_v1: bool = False

    def enabled_modules(self) -> list[str]:
        return sorted(k for k, v in self.modules.items() if v)

    def effective_capabilities(self, role: str | None = None) -> list[str]:
        """Return deduplicated active capability/plugin IDs for this project or role."""
        caps: list[str] = []
        if role and role in self.roles:
            caps.extend(self.roles[role].capabilities)
        else:
            caps.extend(self.capabilities)
            for r in self.roles.values():
                caps.extend(r.capabilities)
        if not caps and self.is_legacy_v1:
            caps.extend(_infer_legacy_capabilities(self.modules, self.profile))
        return list(dict.fromkeys(caps))

    def has_capability(self, cap: str, role: str | None = None) -> bool:
        return cap in self.effective_capabilities(role=role)

    def is_headless(self) -> bool:
        return self.profile == "headless" and not self.has_capability("display-lvgl")

    def role_input_paths(self) -> dict[str, list[str]]:
        """Map firmware role -> git_hygiene input path prefixes."""
        out: dict[str, list[str]] = {}
        gh_roles = self.git_hygiene.get("role_inputs") if isinstance(self.git_hygiene, dict) else None
        if isinstance(gh_roles, dict):
            for k, v in gh_roles.items():
                if isinstance(v, list):
                    out[str(k)] = [str(p) for p in v]
        for rname, rcfg in self.roles.items():
            if rcfg.input_paths and rname not in out:
                out[rname] = list(rcfg.input_paths)
        return out

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": self.schema or SCHEMA_V2,
            "name": self.name,
            "version": self.version,
            "profile": self.profile,
            "board": self.board,
            "port": self.port,
            "capabilities": list(self.capabilities),
            "modules": dict(self.modules),
            "agent": {
                "bootstrap": self.agent_bootstrap,
                "verify": self.agent_verify,
                "cycle": list(self.agent_cycle),
            },
        }
        if self.profile != "headless" or self.has_capability("display-lvgl"):
            data["screen_size"] = self.screen_size
        if self.harness_min_version:
            data["harness"] = {
                "min_version": self.harness_min_version,
                "plugin_api": self.plugin_api,
            }
        if self.plugins:
            data["plugins"] = list(self.plugins)
        if self.roles:
            data["roles"] = {k: v.to_dict() for k, v in self.roles.items()}
        if self.verify:
            data["verify"] = dict(self.verify)
        if self.endpoints:
            data["endpoints"] = dict(self.endpoints)
        if self.git_hygiene:
            data["git_hygiene"] = dict(self.git_hygiene)
        if self.artifacts_dir != ".harness":
            data["artifacts_dir"] = self.artifacts_dir
        if self.claims_dir_env:
            data["claims_dir_env"] = self.claims_dir_env
        return data

    def save(self) -> None:
        path = self.config_path / CONFIG_FILENAME
        path.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_config(start_dir: Path | None = None) -> HarnessConfig | None:
    """Walk up from start_dir looking for harness.json. Return None if not found."""
    d = (start_dir or Path.cwd()).resolve()
    for _ in range(MAX_WALK_UP):
        candidate = d / CONFIG_FILENAME
        if candidate.is_file():
            return _parse(candidate, d)
        parent = d.parent
        if parent == d:
            break
        d = parent
    return None


def _parse(path: Path, config_dir: Path) -> HarnessConfig | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(raw, dict):
        return None

    schema = str(raw.get("schema", "")).strip()
    is_legacy = schema != SCHEMA_V2

    agent = raw.get("agent", {}) if isinstance(raw.get("agent"), dict) else {}
    display = raw.get("display", {}) if isinstance(raw.get("display"), dict) else {}
    harness_meta = raw.get("harness", {}) if isinstance(raw.get("harness"), dict) else {}
    modules = {str(k): bool(v) for k, v in raw.get("modules", {}).items()} if isinstance(raw.get("modules"), dict) else {}

    roles_raw = raw.get("roles", {}) if isinstance(raw.get("roles"), dict) else {}
    roles: dict[str, RoleConfig] = {
        str(rname): RoleConfig.from_dict(str(rname), rval)
        for rname, rval in roles_raw.items()
        if isinstance(rval, dict)
    }

    default_profile = "multi-role" if roles else ("display" if is_legacy else "headless")
    profile = str(raw.get("profile") or default_profile).strip()

    raw_caps = raw.get("capabilities")
    if isinstance(raw_caps, list):
        capabilities = [str(c) for c in raw_caps if c]
    else:
        capabilities = _infer_legacy_capabilities(modules, profile)

    raw_size = raw.get("screen_size", display.get("width", 480))
    try:
        screen_size = int(raw_size)
    except (TypeError, ValueError):
        screen_size = 480

    verify_spec = raw.get("verify", {}) if isinstance(raw.get("verify"), dict) else {}
    if not verify_spec and is_legacy:
        verify_spec = {"type": "visual-golden"}

    return HarnessConfig(
        name=str(raw.get("name", "")),
        version=str(raw.get("version", "0.1.0")),
        board=str(raw.get("board", "")),
        port=str(raw.get("port", "")),
        modules=modules,
        agent_bootstrap=str(agent.get("bootstrap", "esp-harness manifest --json")),
        agent_verify=str(agent.get("verify", "esp-harness verify")),
        agent_cycle=[str(s) for s in agent.get("cycle", ["build", "flash", "verify"])],
        config_path=config_dir,
        screen_size=screen_size,
        schema=schema or SCHEMA_V2,
        profile=profile,
        harness_min_version=str(harness_meta.get("min_version", raw.get("harness_min_version", ""))),
        plugin_api=int(harness_meta.get("plugin_api", PLUGIN_API_VERSION)),
        capabilities=capabilities,
        plugins=[str(p) for p in raw.get("plugins", []) if p] if isinstance(raw.get("plugins"), list) else [],
        roles=roles,
        verify=verify_spec,
        endpoints=dict(raw.get("endpoints", {})) if isinstance(raw.get("endpoints"), dict) else {},
        git_hygiene=dict(raw.get("git_hygiene", {})) if isinstance(raw.get("git_hygiene"), dict) else {},
        artifacts_dir=str(raw.get("artifacts_dir", ".harness")),
        claims_dir_env=str(raw.get("claims_dir_env", "")),
        is_legacy_v1=is_legacy,
    )
