"""Machine-local hardware registry (`hardware.local.json`).

Keeps host-specific COM ports, USB serial numbers, MAC addresses, and flash
sizes out of tracked project files (`harness.json` / scripts / tests).

Schema (`hardware.local.json`, gitignored):

    {
      "schema": "esp-harness-hardware/v1",
      "default_board": "main",
      "boards": {
        "main": {
          "port": "COM9",
          "board": "esp32_s3_touch_amoled_2_16",
          "mac": "AA:BB:CC:DD:EE:FF",
          "flash_size_mb": 16
        }
      }
    }
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REGISTRY_FILENAME = "hardware.local.json"
SCHEMA = "esp-harness-hardware/v1"


@dataclass
class BoardBinding:
    name: str
    port: str
    board: str = ""
    mac: str = ""
    serial_number: str = ""
    flash_size_mb: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None and v != ""}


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


def lookup_local_port(
    *,
    board: str | None = None,
    project_dir: Path | None = None,
) -> str | None:
    """Resolve a machine-local serial port from `hardware.local.json`.

    Matches by explicit `board` key/field first, then `default_board`, then a
    single-entry registry. Returns None if no local binding applies.
    """
    doc = load_registry(project_dir)
    if not doc:
        return None
    boards = doc.get("boards")
    if not isinstance(boards, dict):
        # Also allow compact top-level {"port": "COM9"} form.
        top_port = doc.get("port")
        return str(top_port) if isinstance(top_port, str) and top_port.strip() else None

    if board:
        if board in boards and isinstance(boards[board], dict):
            p = boards[board].get("port")
            if isinstance(p, str) and p.strip():
                return p.strip()
        for entry in boards.values():
            if isinstance(entry, dict) and entry.get("board") == board:
                p = entry.get("port")
                if isinstance(p, str) and p.strip():
                    return p.strip()

    default_key = doc.get("default_board")
    if isinstance(default_key, str) and default_key in boards:
        entry = boards[default_key]
        if isinstance(entry, dict):
            p = entry.get("port")
            if isinstance(p, str) and p.strip():
                return p.strip()

    if len(boards) == 1:
        only = next(iter(boards.values()))
        if isinstance(only, dict):
            p = only.get("port")
            if isinstance(p, str) and p.strip():
                return p.strip()
    return None


def save_binding(
    project_dir: Path,
    binding: BoardBinding,
    *,
    set_default: bool = True,
) -> Path:
    """Create or update `hardware.local.json` in `project_dir`."""
    path = project_dir.resolve() / REGISTRY_FILENAME
    doc: dict[str, Any] = {"schema": SCHEMA, "boards": {}}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except (OSError, ValueError):
            pass
    doc.setdefault("schema", SCHEMA)
    boards = doc.setdefault("boards", {})
    if not isinstance(boards, dict):
        boards = {}
        doc["boards"] = boards
    boards[binding.name] = binding.to_dict()
    if set_default or not doc.get("default_board"):
        doc["default_board"] = binding.name
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path
