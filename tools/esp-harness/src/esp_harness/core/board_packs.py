"""Board Pack discovery, metadata inspection, hardware probing, and scaffolding.

A Board Pack is a self-contained directory describing one physical board:
  - `board.json` (`esp-harness-board/v1` or `v2`): chip target, flash/PSRAM,
    official documentation URL, multi-endpoint USB/UART/HID/BLE/CAN topology,
    and declared hardware capabilities.
  - `sdkconfig.board`: baseline ESP-IDF configuration fragment for this board.
  - Optional `CMakeLists.txt` + BSP sources (`idf_component.yml`).
  - Optional `selftest/` minimal hardware smoke firmware.

Built-in packs live under `<esp-harness>/boards/`; project-local packs under
`<project>/boards/` automatically override or extend them.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BOARD_SCHEMA_V2 = "esp-harness-board/v2"


def monorepo_boards_dir() -> Path | None:
    env_root = os.environ.get("ESP_HARNESS_DEV_ROOT") or os.environ.get("ESP_HARNESS_ROOT")
    if env_root:
        cand = Path(env_root).expanduser().resolve() / "boards"
        if cand.is_dir():
            return cand
    # tools/esp-harness/src/esp_harness/core/board_packs.py -> parents[5] = monorepo root
    cand = Path(__file__).resolve().parents[5] / "boards"
    return cand if cand.is_dir() else None


@dataclass
class BoardPack:
    board_id: str
    name: str
    target: str
    path: Path
    source: str
    schema: str = BOARD_SCHEMA_V2
    flash_size_mb: int | None = None
    psram: dict[str, Any] = field(default_factory=dict)
    docs_url: str = ""
    capabilities: list[str] = field(default_factory=list)
    endpoints: dict[str, Any] = field(default_factory=dict)
    display: dict[str, Any] | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def has_bsp(self) -> bool:
        return (self.path / "CMakeLists.txt").is_file()

    def sdkconfig_fragment(self) -> Path | None:
        p = self.path / "sdkconfig.board"
        return p if p.is_file() else None

    def to_summary(self) -> dict[str, Any]:
        return {
            "id": self.board_id,
            "name": self.name,
            "target": self.target,
            "flash_size_mb": self.flash_size_mb,
            "psram": self.psram,
            "capabilities": list(self.capabilities),
            "endpoints": dict(self.endpoints),
            "display": self.display,
            "docs_url": self.docs_url,
            "has_bsp": self.has_bsp(),
            "has_sdkconfig": self.sdkconfig_fragment() is not None,
            "source": self.source,
            "path": str(self.path),
        }


def _infer_capabilities_from_v1(raw: dict[str, Any]) -> list[str]:
    caps: list[str] = []
    if isinstance(raw.get("display"), dict):
        caps.append("display-lvgl")
    i2c = raw.get("i2c_bus")
    if isinstance(i2c, dict) and isinstance(i2c.get("devices"), dict):
        devs = i2c["devices"]
        if "touch" in devs:
            caps.append("touch")
        if "imu" in devs:
            caps.append("imu")
        if "pmu" in devs:
            caps.append("pmu")
        if "rtc" in devs:
            caps.append("rtc")
    if raw.get("buttons"):
        caps.append("buttons")
    return caps


def _load_board_pack(board_dir: Path, source: str) -> BoardPack | None:
    meta_file = board_dir / "board.json"
    if not meta_file.is_file():
        return None
    try:
        raw = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None

    board_id = str(raw.get("id") or board_dir.name)
    caps = (
        [str(c) for c in raw["capabilities"] if c]
        if isinstance(raw.get("capabilities"), list)
        else _infer_capabilities_from_v1(raw)
    )
    raw_endpoints = raw.get("endpoints")
    endpoints: dict[str, Any] = dict(raw_endpoints) if isinstance(raw_endpoints, dict) else {}
    raw_console = raw.get("console")
    if not endpoints and isinstance(raw_console, dict):
        endpoints = {"flash": dict(raw_console), "console": dict(raw_console)}

    return BoardPack(
        board_id=board_id,
        name=str(raw.get("name") or board_id),
        target=str(raw.get("target") or "esp32s3"),
        path=board_dir.resolve(),
        source=source,
        schema=str(raw.get("schema") or "esp-harness-board/v1"),
        flash_size_mb=raw.get("flash_size_mb"),
        psram=dict(raw.get("psram", {})) if isinstance(raw.get("psram"), dict) else {},
        docs_url=str(raw.get("docs_url") or ""),
        capabilities=caps,
        endpoints=endpoints,
        display=dict(raw["display"]) if isinstance(raw.get("display"), dict) else None,
        raw=raw,
    )


def list_board_packs(*, project_dir: Path | None = None) -> list[BoardPack]:
    """Discover all available Board Packs (project-local overrides built-in by ID)."""
    found: dict[str, BoardPack] = {}
    builtin = monorepo_boards_dir()
    if builtin is not None:
        for child in sorted(builtin.iterdir()):
            if child.is_dir():
                bp = _load_board_pack(child, "builtin")
                if bp is not None:
                    found[bp.board_id] = bp

    if project_dir is not None:
        local_boards = project_dir.resolve() / "boards"
        if local_boards.is_dir():
            for child in sorted(local_boards.iterdir()):
                if child.is_dir():
                    bp = _load_board_pack(child, "project")
                    if bp is not None:
                        found[bp.board_id] = bp

    return [found[k] for k in sorted(found)]


def get_board_pack(board_id: str, *, project_dir: Path | None = None) -> BoardPack | None:
    for bp in list_board_packs(project_dir=project_dir):
        if bp.board_id == board_id:
            return bp
    return None


def probe_board(port: str, *, before: str = "default-reset") -> dict[str, Any]:
    """Read-only esptool hardware fact probe (chip, MAC, JEDEC flash size; zero flash writes)."""
    try:
        import esptool.cmds as cmds  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "esptool is required for `board probe`. Install with: pip install 'esp-harness[flash]'"
        ) from exc

    esp = cmds.detect_chip(port=port, baud=115200, connect_mode=before, trace_enabled=False)
    try:
        chip = esp.get_chip_description()
        mac = ":".join(f"{b:02x}" for b in esp.read_mac())
        cmds.attach_flash(esp)
        flash_str = cmds.detect_flash_size(esp)
        m = re.match(r"^(\d+)\s*MB$", str(flash_str or "").strip(), re.IGNORECASE)
        flash_mb = int(m.group(1)) if m else None
        target = str(getattr(esp, "CHIP_NAME", "esp32s3")).lower().replace("-", "")
        return {
            "ok": True,
            "writes_flash": False,
            "port": port,
            "target": target,
            "chip": chip,
            "mac": mac,
            "flash_size_str": flash_str,
            "flash_size_mb": flash_mb,
        }
    finally:
        if getattr(esp, "_port", None) is not None:
            try:
                esp._port.close()
            except Exception:
                pass


def scaffold_board_pack(
    target_dir: Path,
    board_id: str,
    *,
    name: str = "",
    target: str = "esp32s3",
    flash_size_mb: int = 8,
    psram_mb: int = 0,
    psram_mode: str = "quad",
    docs_url: str = "",
    capabilities: list[str] | None = None,
    dual_usb: bool = False,
) -> list[str]:
    """Generate a self-contained Board Pack directory (`board.json`, `sdkconfig.board`, `selftest/`)."""
    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", board_id.strip().lower()).strip("_")
    if not slug:
        raise ValueError("board_id must contain alphanumeric characters")
    if target_dir.exists() and any(target_dir.iterdir()):
        raise FileExistsError(f"Board pack directory already exists and is not empty: {target_dir}")

    caps = list(capabilities or (["usb-hid"] if dual_usb else []))
    endpoints: dict[str, Any] = (
        {
            "flash": {"transport": "usb_uart", "note": "Dedicated UART0 USB bridge"},
            "console": {"transport": "usb_uart", "note": "Shared with flash UART0 so USB-OTG stays free"},
            "aux": {"usb_otg": {"transport": "usb_otg", "note": "Native USB-OTG (TinyUSB HID/MSC/CDC)"}},
        }
        if dual_usb
        else {
            "flash": {"transport": "usb_serial_jtag", "vid": "0x303A", "pid": "0x1001"},
            "console": {"transport": "usb_serial_jtag", "vid": "0x303A", "pid": "0x1001"},
        }
    )

    board_doc: dict[str, Any] = {
        "schema": BOARD_SCHEMA_V2,
        "id": slug,
        "name": name or slug,
        "target": target,
        "flash_size_mb": flash_size_mb,
        "psram": {"size_mb": psram_mb, "mode": psram_mode} if psram_mb > 0 else {"size_mb": 0},
        "docs_url": docs_url,
        "capabilities": caps,
        "endpoints": endpoints,
    }

    sdk_lines = [
        f'CONFIG_IDF_TARGET="{target}"',
        f"CONFIG_ESPTOOLPY_FLASHSIZE_{flash_size_mb}MB=y",
    ]
    if psram_mb > 0:
        sdk_lines.append("CONFIG_SPIRAM=y")
        sdk_lines.append(f"CONFIG_SPIRAM_MODE_{psram_mode.upper()}=y")
    if dual_usb:
        sdk_lines.append("CONFIG_ESP_CONSOLE_UART_DEFAULT=y")
        sdk_lines.append("CONFIG_HARNESS_CONSOLE_TRANSPORT_UART=y")
        sdk_lines.append("CONFIG_HARNESS_CONSOLE_UART_NUM=0")
    else:
        sdk_lines.append("CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y")

    created: list[str] = []

    def _write(rel: str, content: str) -> None:
        full = target_dir / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
        created.append(rel)

    _write("board.json", json.dumps(board_doc, indent=2, ensure_ascii=False) + "\n")
    _write("sdkconfig.board", "\n".join(sdk_lines) + "\n")
    _write(
        "README.md",
        f"# {name or slug}\n\n"
        f"- Board ID: `{slug}`\n"
        f"- Target: `{target}`\n"
        f"- Flash: `{flash_size_mb} MB`\n"
        f"- Capabilities: `{', '.join(caps) or 'headless'}`\n"
        f"- Official Docs: {docs_url or 'TBD'}\n",
    )
    _write(
        "selftest/README.md",
        f"# {slug} Hardware Self-Test\n\n"
        "Use `esp-harness-console` + `esp-harness-probe` to verify GPIOs, power rails, and endpoints on bring-up.\n",
    )
    return created
