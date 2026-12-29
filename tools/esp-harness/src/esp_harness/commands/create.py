"""`esp-harness create` — scaffold a headless, display, or multi-role project with harness.json v2.

Profiles:
  - `headless`: zero-LVGL, zero-Pillow skeleton using `esp-harness-console` +
    `esp-harness-probe` + any requested hardware capability plugins (e.g.
    `--caps usb-hid` for `esp32-mos-mouse-test`).
  - `display`: LVGL 9 scene framework starter (backward-compatible default when
    called programmatically via `run_create()` without `profile`).
  - `multi-role`: dual-firmware skeleton (`gauge` / `bridge` or custom roles)
    with role-scoped `git_hygiene.input_paths`.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from esp_harness import __version__
from esp_harness.core import board_packs
from esp_harness.core.config import HarnessConfig, PLUGIN_API_VERSION, RoleConfig, SCHEMA_V2
from esp_harness.core.modules import default_modules
from esp_harness.exit_codes import GENERIC_ERROR, OK
from esp_harness.output import Output


def _c_safe(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    if s and s[0].isdigit():
        s = "_" + s
    return s


# ── Templates ────────────────────────────────────────────────────────

DISPLAY_CLAUDE_MD = """\
# CLAUDE.md

## Bootstrap
Run `esp-harness manifest --json` to discover all project capabilities.
Do this at the start of every session.

## Development Cycle
Run `esp-harness cycle` after code changes (build + flash + verify).

## Adding Features
- New scene: create `main/scenes/scene_<name>.c`, register in `app_main.c`
- New command: `console_protocol_register()` -- auto-surfaces in manifest
- New plugin: `esp-harness plugin enable <plugin>` or `esp-harness plugin scaffold <name>`

## Verification
- `esp-harness screenshot` -- capture device screen
- `esp-harness verify` -- run configured verifier
- `esp-harness console --cmd "?stat" --json` -- device health
- `esp-harness git-hygiene --production-gate` -- pre-release hygiene gate

## Key Files
- `harness.json` -- project config (schema v2, profile, capabilities, verify)
- `main/__CNAME___main.c` -- entry point
- `main/scenes/` -- UI scenes
"""

HEADLESS_AGENTS_MD = """\
# AGENTS.md — __NAME__

Business-agnostic headless ESP32 project hosted on `esp-harness` v4.

## Bootstrap
Run `esp-harness manifest --json` at session start to inspect active core commands,
enabled hardware capability plugins, and live firmware commands.

## Development Cycle
- `esp-harness build` — compile firmware (`idf.py build`)
- `esp-harness flash` — flash target board (use `--profile production` for gated releases)
- `esp-harness verify` — run configured headless verifier (`pytest -q`)
- `esp-harness cycle` — run build + flash + verify end to end
- `esp-harness recover` — software USB-Serial-JTAG ROM recovery (no manual replug)
- `esp-harness git-hygiene --production-gate` — verify clean tree & remote sync

## Extending Hardware Capabilities
- Enable built-in plugin: `esp-harness plugin enable <usb-hid|display-fb|can-bus|bench-perf|display-lvgl>`
- Create custom plugin: `esp-harness plugin scaffold <name> --register`
- Add new board: `esp-harness board probe` -> `esp-harness board scaffold <board-id>`

## Display Visual Gate (When Screen Present)
- Any firmware rendering pixels to a screen (even zero-LVGL status text) MUST wire `esp-harness-fb` (`?dump`), enable `display-fb`, capture via `esp-harness fb-capture`, and visually inspect the resulting PNG before reporting display work ready.

## Key Files
- `harness.json` — single source of truth (profile, capabilities, endpoints, verify)
- `main/__CNAME___main.c` — zero-LVGL firmware entry point
- `tests/test_smoke.py` — host-in-the-loop pytest regression suite
"""

HEADLESS_CLAUDE_MD = """\
@AGENTS.md

Bootstrap: run `esp-harness manifest --json` at the start of every session.
"""

TOP_CMAKE_DISPLAY = """\
cmake_minimum_required(VERSION 3.16)

if(DEFINED ENV{ESP_HARNESS_DEV_ROOT} AND NOT "$ENV{ESP_HARNESS_DEV_ROOT}" STREQUAL "")
    set(_ESP_HARNESS_ROOT "$ENV{ESP_HARNESS_DEV_ROOT}")
elseif(DEFINED ENV{ESP_HARNESS_ROOT} AND NOT "$ENV{ESP_HARNESS_ROOT}" STREQUAL "")
    set(_ESP_HARNESS_ROOT "$ENV{ESP_HARNESS_ROOT}")
else()
    get_filename_component(_ESP_HARNESS_ROOT "${CMAKE_CURRENT_LIST_DIR}/../esp-harness" ABSOLUTE)
endif()

set(EXTRA_COMPONENT_DIRS
    "${_ESP_HARNESS_ROOT}/components"
    "${_ESP_HARNESS_ROOT}/boards"
)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(__NAME__)
"""

TOP_CMAKE_HEADLESS = """\
cmake_minimum_required(VERSION 3.16)

if(DEFINED ENV{ESP_HARNESS_DEV_ROOT} AND NOT "$ENV{ESP_HARNESS_DEV_ROOT}" STREQUAL "")
    set(_ESP_HARNESS_ROOT "$ENV{ESP_HARNESS_DEV_ROOT}")
elseif(DEFINED ENV{ESP_HARNESS_ROOT} AND NOT "$ENV{ESP_HARNESS_ROOT}" STREQUAL "")
    set(_ESP_HARNESS_ROOT "$ENV{ESP_HARNESS_ROOT}")
else()
    get_filename_component(_ESP_HARNESS_ROOT "${CMAKE_CURRENT_LIST_DIR}/../esp-harness" ABSOLUTE)
endif()

list(APPEND EXTRA_COMPONENT_DIRS
    "${_ESP_HARNESS_ROOT}/components/esp-harness-console"
    "${_ESP_HARNESS_ROOT}/components/esp-harness-probe"
    "${_ESP_HARNESS_ROOT}/components/esp-harness-ota"
    "${_ESP_HARNESS_ROOT}/components/esp-harness-nvs"
__EXTRA_COMPONENTS__)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(__NAME__)
"""

MAIN_CMAKE_DISPLAY = """\
idf_component_register(
    SRCS
        "__NAME___main.c"
        "scenes/scene_hello.c"
    INCLUDE_DIRS "." "scenes"
    REQUIRES
        lvgl__lvgl
        esp-harness-core
        __BOARD__
)
"""

MAIN_CMAKE_HEADLESS = """\
idf_component_register(
    SRCS
        "__NAME___main.c"
    INCLUDE_DIRS "."
    REQUIRES
        nvs_flash
        esp-harness-console
        esp-harness-probe
__EXTRA_REQUIRES__)
"""

MAIN_C_DISPLAY = """\
#include <stdio.h>
#include "nvs_flash.h"
#include "bsp/esp-bsp.h"
#include "harness/console_protocol.h"
#include "harness/scene_framework.h"
#include "harness/default_cmds.h"
#include "scenes/scenes.h"

void app_main(void)
{
    nvs_flash_init();
    lv_display_t *disp = bsp_display_start();
    bsp_display_lock((uint32_t)-1);

    harness_stat_bind_display(disp);
    lv_obj_t *scr = lv_screen_active();
    scene_fw_init(scr);
    scene_fw_register(&scene_hello);
    scene_fw_show(0);

    bsp_display_unlock();

    harness_default_register();
    console_protocol_init();
}
"""

MAIN_C_HEADLESS = """\
#include <stdio.h>
#include "nvs_flash.h"
#include "harness/console_protocol.h"
#include "harness/probe.h"
__EXTRA_INCLUDES__
static int cmd_app_info(const console_args_t *args)
{
    (void)args;
    console_reply_ok("{\\"app\\":\\"__NAME__\\",\\"profile\\":\\"headless\\"}");
    return 0;
}

void app_main(void)
{
    nvs_flash_init();
    console_protocol_init();
    harness_probe_register_console();
__EXTRA_INIT__
    static const console_cmd_t info_cmd = {
        .name = "?app",
        .fn = cmd_app_info,
        .help = "Report headless application identity",
    };
    console_protocol_register(&info_cmd);
}
"""

SCENE_HELLO = """\
#include "scenes.h"
#include "lvgl.h"

static void init(scene_t *s, lv_obj_t *parent)
{
    s->container = parent;
    lv_obj_t *lbl = lv_label_create(parent);
    lv_label_set_text(lbl, "__NAME__");
    lv_obj_set_style_text_font(lbl, &lv_font_montserrat_28, 0);
    lv_obj_set_style_text_color(lbl, lv_color_white(), 0);
    lv_obj_center(lbl);
}

scene_t scene_hello = {
    .id          = "hello",
    .display_name = "Hello",
    .description = "starter scene",
    .tags        = "demo",
    .init        = init,
};
"""

SCENES_H = """\
#pragma once
#include "harness/scene_framework.h"

extern scene_t scene_hello;
"""

SDKCONFIG_DISPLAY = """\
CONFIG_IDF_TARGET="esp32s3"
CONFIG_ESPTOOLPY_FLASHSIZE_16MB=y
CONFIG_SPIRAM=y
CONFIG_SPIRAM_MODE_OCT=y
CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y
CONFIG_LV_USE_SNAPSHOT=y
CONFIG_LV_FONT_MONTSERRAT_14=y
CONFIG_LV_FONT_MONTSERRAT_22=y
CONFIG_LV_FONT_MONTSERRAT_28=y
CONFIG_LV_FONT_MONTSERRAT_48=y
"""

SDKCONFIG_HEADLESS = """\
CONFIG_IDF_TARGET="esp32s3"
CONFIG_ESPTOOLPY_FLASHSIZE_8MB=y
CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y
"""

PARTITIONS = """\
# Name,   Type, SubType, Offset,  Size, Flags
nvs,      data, nvs,     ,        0x6000,
phy_init, data, phy,     ,        0x1000,
ota_0,    app,  ota_0,   ,        0x1E0000,
ota_1,    app,  ota_1,   ,        0x1E0000,
otadata,  data, ota,     ,        0x2000,
"""

GITIGNORE = """\
build/
managed_components/
sdkconfig
sdkconfig.old
hardware.local.json
.harness/
"""

HEADLESS_TEST_SMOKE = """\
\"\"\"Host-in-the-loop smoke test for __NAME__ (auto-wired to esp-harness pytest fixtures).\"\"\"
from __future__ import annotations

from esp_harness.core.config import load_config


def test_harness_config_is_headless():
    cfg = load_config()
    assert cfg is not None
    assert cfg.name == "__NAME__"
    assert cfg.profile == "headless"
    assert not cfg.has_capability("display-lvgl")


def test_device_ping_when_connected(harness_session):
    resp = harness_session.send("?ping", timeout=3.0)
    assert resp.ok and "pong" in resp.text
"""

README_DISPLAY = """\
# __NAME__

Built with [esp-harness](https://github.com/Caldis/esp-harness) v4.

## Quick start

```bash
esp-harness manifest --json
esp-harness build
esp-harness flash
esp-harness verify
```
"""

README_HEADLESS = """\
# __NAME__

Business-agnostic headless ESP32 project hosted on [esp-harness](https://github.com/Caldis/esp-harness) v4.

## Quick start

```bash
esp-harness manifest --no-device --json
esp-harness doctor
esp-harness build
esp-harness flash
esp-harness verify
```
"""


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def run_create(
    name: str,
    target: Path,
    *,
    board: str,
    port: str,
    profile: str = "display",
    capabilities: list[str] | None = None,
) -> int:
    """Core logic, separated from CLI for testability."""
    if target.exists() and any(target.iterdir()):
        return GENERIC_ERROR

    cname = _c_safe(name)
    target.mkdir(parents=True, exist_ok=True)

    caps = list(capabilities or [])
    if profile == "display" and "display-lvgl" not in caps:
        caps.insert(0, "display-lvgl")
    if profile == "display" and "bench-perf" not in caps:
        caps.append("bench-perf")

    bp = board_packs.get_board_pack(board)
    endpoints = dict(bp.endpoints) if bp and bp.endpoints else {}

    mods = default_modules(profile=profile)
    for c in caps:
        if c in mods:
            mods[c] = True

    verify_spec = (
        {"type": "command", "cmd": ["pytest", "-q", "-k", "not when_connected"]}
        if profile == "headless"
        else {"type": "visual-golden"}
    )

    roles: dict[str, RoleConfig] = {}
    if profile == "multi-role":
        roles = {
            "primary": RoleConfig(
                name="primary",
                cmake_dir=".",
                boards=[board],
                profiles=["development", "production"],
                capabilities=list(caps),
                input_paths=["main/", "components/", "CMakeLists.txt", "sdkconfig.defaults"],
            )
        }

    cfg = HarnessConfig(
        name=name,
        version="0.1.0",
        board=board,
        port=port,
        modules=mods,
        agent_bootstrap="esp-harness manifest --json",
        agent_verify="esp-harness verify",
        agent_cycle=["build", "flash", "verify"] if profile != "headless" else ["build", "verify"],
        config_path=target,
        schema=SCHEMA_V2,
        profile=profile,
        harness_min_version=__version__,
        plugin_api=PLUGIN_API_VERSION,
        capabilities=caps,
        roles=roles,
        verify=verify_spec,
        endpoints=endpoints,
    )
    cfg.save()

    if profile == "headless":
        has_hid = "usb-hid" in caps or "ble-hid" in caps or "hid" in caps
        extra_comp = '    "${_ESP_HARNESS_ROOT}/components/esp-harness-hid"\n' if has_hid else ""
        extra_req = "        esp-harness-hid\n" if has_hid else ""
        extra_inc = '#include "harness/hid.h"\n' if has_hid else ""
        extra_init = "    harness_hid_register_console();\n" if has_hid else ""

        sdk_text = SDKCONFIG_HEADLESS
        if bp is not None:
            frag = bp.sdkconfig_fragment()
            if frag is not None:
                sdk_text = frag.read_text(encoding="utf-8")

        files = {
            "AGENTS.md": HEADLESS_AGENTS_MD.replace("__NAME__", name).replace("__CNAME__", cname),
            "CLAUDE.md": HEADLESS_CLAUDE_MD,
            "README.md": README_HEADLESS.replace("__NAME__", name),
            "CMakeLists.txt": TOP_CMAKE_HEADLESS.replace("__NAME__", cname).replace("__EXTRA_COMPONENTS__", extra_comp),
            "sdkconfig.defaults": sdk_text,
            "partitions.csv": PARTITIONS,
            ".gitignore": GITIGNORE,
            f"main/{cname}_main.c": (
                MAIN_C_HEADLESS.replace("__NAME__", cname)
                .replace("__EXTRA_INCLUDES__", extra_inc)
                .replace("__EXTRA_INIT__", extra_init)
            ),
            "main/CMakeLists.txt": MAIN_CMAKE_HEADLESS.replace("__NAME__", cname).replace("__EXTRA_REQUIRES__", extra_req),
            "tests/test_smoke.py": HEADLESS_TEST_SMOKE.replace("__NAME__", name),
        }
    else:
        files = {
            "CLAUDE.md": DISPLAY_CLAUDE_MD.replace("__CNAME__", cname),
            "README.md": README_DISPLAY.replace("__NAME__", name),
            "CMakeLists.txt": TOP_CMAKE_DISPLAY.replace("__NAME__", cname),
            "sdkconfig.defaults": SDKCONFIG_DISPLAY,
            "partitions.csv": PARTITIONS,
            ".gitignore": GITIGNORE,
            f"main/{cname}_main.c": MAIN_C_DISPLAY,
            "main/scenes/scene_hello.c": SCENE_HELLO.replace("__NAME__", cname),
            "main/scenes/scenes.h": SCENES_H,
            "main/CMakeLists.txt": MAIN_CMAKE_DISPLAY.replace("__NAME__", cname).replace("__BOARD__", board),
        }

    for relpath, content in files.items():
        _write(target / relpath, content)

    (target / ".harness").mkdir(exist_ok=True)
    if profile != "headless":
        (target / ".harness" / "golden").mkdir(exist_ok=True)

    return OK


def add_subparser(sub, add_common_flags) -> None:
    p = sub.add_parser(
        "create",
        help="Scaffold a new headless, display, or multi-role project with harness.json v2.",
        description="Generate a complete ESP32 agent project skeleton.",
    )
    p.add_argument("name", help="Project name (used for directory and C identifiers)")
    p.add_argument(
        "--profile",
        choices=["headless", "display", "multi-role"],
        default="display",
        help="Project profile: headless (zero-LVGL), display (LVGL 9), or multi-role.",
    )
    p.add_argument(
        "--board",
        default=None,
        help="Board Pack ID (defaults to esp32_s3_devkitc_dual_usb for headless, esp32_s3_touch_amoled_2_16 for display).",
    )
    p.add_argument(
        "--caps",
        default="",
        help="Comma-separated hardware capability plugins to enable (e.g. usb-hid,can-bus).",
    )
    p.add_argument("--port", default="", help="Serial port (default: auto-detect)")
    p.add_argument("--dir", default=None, help="Parent directory (default: cwd)")
    add_common_flags(p)


def run(args: argparse.Namespace, output: Output) -> int:
    parent = Path(args.dir) if args.dir else Path.cwd()
    target = parent / args.name
    profile = getattr(args, "profile", "display") or "display"
    board = args.board or (
        "esp32_s3_devkitc_dual_usb" if profile == "headless" else "esp32_s3_touch_amoled_2_16"
    )
    caps = [c.strip() for c in str(getattr(args, "caps", "")).split(",") if c.strip()]

    port = args.port
    if not port:
        try:
            from esp_harness.core import ports as ports_mod
            info, _ = ports_mod.detect_one_esp_port()
            port = info.port if info else ""
        except Exception:
            port = ""

    code = run_create(args.name, target, board=board, port=port, profile=profile, capabilities=caps)
    if code != OK:
        output.failure(exit_code=code, error=f"Target {target} already exists and is not empty")
        return code

    output.success(
        {
            "project": str(target),
            "profile": profile,
            "board": board,
            "capabilities": caps,
            "port": port,
            "harness_json": str(target / "harness.json"),
        },
        human=f"Created {profile} project {target} (board={board})\n"
              f"  esp-harness manifest --no-device --json\n"
              f"  esp-harness build && esp-harness verify",
    )
    return OK
