"""Machine-local hardware registry (`hardware.local.json`) — v1 & v2 multi-endpoint support.

Keeps host-specific serial ports, chip MACs, USB serial numbers, multi-endpoint
topologies (flash port vs console port vs aux USB-HID/BLE/CAN endpoints), and
`last_firmware` tracking out of version-controlled files.

Transparently reads three schemas:
  1. `esp-harness-hardware/v2` (`devices` map with multi-endpoint topology)
  2. `esp-harness-hardware/v1` (`boards` map with static `port`)
  3. Vehicle-dashboard `instances` schema (`instances` map with `chip_mac`, `usb_serial`, `role`, `board_id`)
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

REGISTRY_FILENAME = "hardware.local.json"
SCHEMA = "esp-harness-hardware/v1"
SCHEMA_V2 = "esp-harness-hardware/v2"
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}$")


@dataclass
class EndpointSpec:
    """Describes one physical or logical endpoint on a hardware device."""

    kind: str = "serial"  # serial | usb_jtag | usb_uart | usb_hid | ble | can
    port: str = ""
    vid: str = ""
    pid: str = ""
    usb_serial: str = ""
    location: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EndpointSpec":
        return cls(
            kind=str(raw.get("kind", "serial")),
            port=str(raw.get("port", "")),
            vid=str(raw.get("vid", "")),
            pid=str(raw.get("pid", "")),
            usb_serial=str(raw.get("usb_serial", "")),
            location=str(raw.get("location", "")),
        )


@dataclass
class BoardBinding:
    """Backward-compatible single- or multi-endpoint local device binding."""

    name: str
    port: str = ""
    board: str = ""
    role: str = "default"
    mac: str = ""
    serial_number: str = ""
    flash_size_mb: int | None = None
    psram_size_mb: int | None = None
    flash_endpoint: EndpointSpec | None = None
    console_endpoint: EndpointSpec | None = None
    aux_endpoints: dict[str, EndpointSpec] = field(default_factory=dict)
    last_firmware: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name}
        if self.port:
            out["port"] = self.port
        if self.board:
            out["board"] = self.board
        if self.role and self.role != "default":
            out["role"] = self.role
        if self.mac:
            out["mac"] = self.mac.lower()
        if self.serial_number:
            out["serial_number"] = self.serial_number
        if self.flash_size_mb is not None:
            out["flash_size_mb"] = self.flash_size_mb
        if self.psram_size_mb is not None:
            out["psram_size_mb"] = self.psram_size_mb
        if self.flash_endpoint is not None:
            out["flash_endpoint"] = self.flash_endpoint.to_dict()
        if self.console_endpoint is not None:
            out["console_endpoint"] = self.console_endpoint.to_dict()
        if self.aux_endpoints:
            out["aux_endpoints"] = {k: v.to_dict() for k, v in self.aux_endpoints.items()}
        if self.last_firmware:
            out["last_firmware"] = dict(self.last_firmware)
        return out


def normalize_mac(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = re.sub(r"[^0-9a-fA-F]", "", raw.strip()).lower()
    if len(cleaned) != 12:
        return raw.strip().lower()
    return ":".join(cleaned[i : i + 2] for i in range(0, 12, 2))


def find_registry_path(start_dir: Path | None = None, *, max_walk_up: int = 8) -> Path | None:
    d = (start_dir or Path.cwd()).resolve()
    for _ in range(max_walk_up):
        candidate = d / REGISTRY_FILENAME
        if candidate.is_file():
            return candidate
        if d.parent == d:
            break
        d = d.parent
    return None


def load_registry(start_dir: Path | None = None) -> dict[str, Any] | None:
    path = find_registry_path(start_dir)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def list_bindings(start_dir: Path | None = None) -> list[BoardBinding]:
    """Return normalized bindings across v2 `devices`, v1 `boards`, and vehicle `instances`."""
    doc = load_registry(start_dir)
    if not doc:
        return []

    raw_map: dict[str, Any] = {}
    if isinstance(doc.get("devices"), dict):
        raw_map = doc["devices"]
    elif isinstance(doc.get("boards"), dict):
        raw_map = doc["boards"]
    elif isinstance(doc.get("instances"), dict):
        raw_map = doc["instances"]

    bindings: list[BoardBinding] = []
    for key, entry in raw_map.items():
        if not isinstance(entry, dict):
            continue
        fe = EndpointSpec.from_dict(entry["flash_endpoint"]) if isinstance(entry.get("flash_endpoint"), dict) else None
        ce = EndpointSpec.from_dict(entry["console_endpoint"]) if isinstance(entry.get("console_endpoint"), dict) else None
        aux: dict[str, EndpointSpec] = {}
        if isinstance(entry.get("aux_endpoints"), dict):
            for ak, av in entry["aux_endpoints"].items():
                if isinstance(av, dict):
                    aux[str(ak)] = EndpointSpec.from_dict(av)
        bindings.append(
            BoardBinding(
                name=str(entry.get("id") or entry.get("name") or key),
                port=str(entry.get("port") or (ce.port if ce else "") or (fe.port if fe else "")),
                board=str(entry.get("board") or entry.get("board_id") or ""),
                role=str(entry.get("role") or "default"),
                mac=normalize_mac(entry.get("mac") or entry.get("chip_mac")),
                serial_number=str(entry.get("serial_number") or entry.get("usb_serial") or ""),
                flash_size_mb=entry.get("flash_size_mb"),
                psram_size_mb=entry.get("psram_size_mb"),
                flash_endpoint=fe,
                console_endpoint=ce,
                aux_endpoints=aux,
                last_firmware=entry.get("last_firmware") if isinstance(entry.get("last_firmware"), dict) else None,
            )
        )
    return bindings


def match_live_port(binding: BoardBinding, live_ports: list[Any], *, endpoint: str = "console") -> str | None:
    """Resolve a binding's dynamic OS port from live pyserial PortInfo candidates."""
    ep = binding.flash_endpoint if endpoint == "flash" else binding.console_endpoint
    target_serial = normalize_mac((ep.usb_serial if ep and ep.usb_serial else "") or binding.serial_number or binding.mac)
    target_loc = ep.location if ep and ep.location else ""

    matches: list[str] = []
    for p in live_ports:
        p_serial = normalize_mac(getattr(p, "serial_number", None))
        p_loc = str(getattr(p, "location", None) or "")
        if target_serial and p_serial and p_serial == target_serial:
            matches.append(str(getattr(p, "port", "")))
        elif target_loc and p_loc and p_loc == target_loc:
            matches.append(str(getattr(p, "port", "")))

    unique = list(dict.fromkeys(m for m in matches if m))
    if len(unique) == 1:
        return unique[0]
    if ep and ep.port:
        return ep.port
    if binding.port:
        return binding.port
    return None


def lookup_local_port(
    *,
    board: str | None = None,
    device: str | None = None,
    endpoint: str = "console",
    project_dir: Path | None = None,
) -> str | None:
    """Resolve a machine-local serial port from `hardware.local.json`.

    Matches explicit `device`, then `board`, then `default_board`/`default_device`,
    then a single-entry registry. Falls back to dynamic USB serial matching when
    a binding carries a MAC/serial without a static port.
    """
    doc = load_registry(project_dir)
    if not doc:
        return None

    # Compact top-level {"port": "..."} form
    if not any(isinstance(doc.get(k), dict) for k in ("devices", "boards", "instances")):
        top_port = doc.get("port")
        return str(top_port) if isinstance(top_port, str) and top_port.strip() else None

    bindings = list_bindings(project_dir)
    chosen: BoardBinding | None = None

    if device:
        for b in bindings:
            if b.name == device:
                chosen = b
                break
    if chosen is None and board:
        for b in bindings:
            if b.name == board or b.board == board:
                chosen = b
                break
    if chosen is None:
        default_key = doc.get("default_device") or doc.get("default_board")
        if isinstance(default_key, str):
            for b in bindings:
                if b.name == default_key:
                    chosen = b
                    break
    if chosen is None and len(bindings) == 1:
        chosen = bindings[0]
    if chosen is None:
        return None

    ep = chosen.flash_endpoint if endpoint == "flash" else chosen.console_endpoint
    has_live_identity = bool(
        chosen.serial_number
        or chosen.mac
        or (ep and (ep.usb_serial or ep.location))
    )

    # Prefer live MAC / USB serial / USB location match when identity metadata exists,
    # falling back to static cached endpoint/board port inside `match_live_port`.
    if has_live_identity:
        try:
            from esp_harness.core.ports import list_all_ports
            matched = match_live_port(chosen, list_all_ports(), endpoint=endpoint)
            if matched:
                return matched
        except Exception:
            pass

    if ep and ep.port:
        return ep.port
    if chosen.port:
        return chosen.port
    return None


def compute_firmware_parity(bindings: list[BoardBinding]) -> dict[str, Any]:
    """Check whether all devices sharing the same `(role, board)` run identical firmware."""
    by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for b in bindings:
        if not b.board or not b.last_firmware:
            continue
        key = (b.role, b.board)
        by_group.setdefault(key, []).append(
            {
                "device": b.name,
                "profile": b.last_firmware.get("profile"),
                "artifact_sha256": b.last_firmware.get("artifact_sha256"),
                "elf_sha256": b.last_firmware.get("elf_sha256"),
            }
        )

    mismatches: list[dict[str, Any]] = []
    for (role, board), entries in by_group.items():
        if len(entries) < 2:
            continue
        sigs = {(e.get("profile"), e.get("artifact_sha256") or e.get("elf_sha256")) for e in entries}
        if len(sigs) > 1:
            mismatches.append({"role": role, "board": board, "devices": entries})

    return {"consistent": len(mismatches) == 0, "mismatches": mismatches}


def save_binding(
    project_dir: Path,
    binding: BoardBinding,
    *,
    set_default: bool = True,
    schema: str = SCHEMA,
) -> Path:
    """Create or update `hardware.local.json` in `project_dir`."""
    path = project_dir.resolve() / REGISTRY_FILENAME
    doc: dict[str, Any] = {"schema": schema, "boards": {}}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except (OSError, ValueError):
            pass

    target_key = "devices" if (schema == SCHEMA_V2 or "devices" in doc) else "boards"
    doc.setdefault("schema", schema)
    bucket = doc.setdefault(target_key, {})
    if not isinstance(bucket, dict):
        bucket = {}
        doc[target_key] = bucket
    bucket[binding.name] = binding.to_dict()

    default_field = "default_device" if target_key == "devices" else "default_board"
    if set_default or not doc.get(default_field):
        doc[default_field] = binding.name
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path
