# AGENTS.md — esp-harness

`esp-harness` is the reusable ESP-IDF foundation (C components, board BSPs, and host Python CLI/library) shared by upper-layer ESP32 projects (`esp32-agent-dashboard`, `esp32-vehicle-dashboard`, and future devices).

## Repository Layout

- `components/esp-harness-console/` — Zero-LVGL line-protocol console (`OK:` / `ERR:` / `EVT:` + `<TAG>_BEGIN/END` payloads, G-7 single-source tokenizer `harness/console_tokenize.h`, queued `ESP_LOG` ring buffer `harness/console_log_buffer.h`, checked USB-Serial/JTAG or UART TX via Kconfig, raw binary stream handoff).
- `components/esp-harness-ui/` — LVGL 9 UI harness built on `esp-harness-console` (scene framework, toast/progress overlays, `?stat`/`?dump`/`scene`/`tap`/`swipe`, `apple_ease`, `spring`, `ui_motion`, pure `?perf`).
- `components/esp-harness-core/` — Compatibility meta-component requiring `esp-harness-console` + `esp-harness-ui`.
- `components/esp-harness-util/` — Zero-LVGL utilities (`harness/tiny_json.h`).
- `components/esp-harness-ota/` — Optional zero-LVGL dual-slot USB OTA receiver (`harness/fw_update.h`, `harness/fw_update_console.h`).
- `components/esp-harness-nvs/` — Optional zero-LVGL versioned CRC32 + generation CAS NVS blob store (`harness/nvs_store.h`).
- `boards/esp32_s3_touch_amoled_2_16/` — Waveshare 2.16" AMOLED BSP (`board.json`, `bsp/rtc.h` PCF85063A, `bsp/pmu.h` AXP2101).
- `sim-base/` — Board-agnostic host simulator stubs (`mock_bsp.{h,c}` + ESP-IDF header shims).
- `tools/esp-harness/` — Host Python CLI & importable library (`esp_harness`).

## Non-Negotiable Engineering Rules

1. **LVGL 9 locking**: Every LVGL API call (including `lv_async_call`, which mutates the global timer list) from non-LVGL tasks MUST hold `bsp_display_lock((uint32_t)-1)` and release it BEFORE blocking on any semaphore/I/O.
2. **Zero-LVGL boundary**: Never introduce `lvgl` or board BSP headers into `esp-harness-console`, `esp-harness-util`, `esp-harness-ota`, or `esp-harness-nvs`. Headless and vehicle targets consume them directly.
3. **Single-source tokenizer**: `components/esp-harness-console/include/harness/console_tokenize.h` and `tools/esp-harness/src/esp_harness/core/parser.py` MUST stay 1:1. Always verify with `pytest tools/esp-harness/tests/test_c_tokenizer_parity.py`.
4. **Serial safety**: Always open ports via `esp_harness.core.serial_io.open_serial()` (sets `dtr=False, rts=False` before `open()` so USB-Serial/JTAG never resets the chip). Resolve ports via `esp_harness.core.ports.resolve_port()` (CLI `--port` → `hardware.local.json` → `harness.json` → auto). Never hardcode `COM9` or Windows drive paths in reusable code.
5. **CLI & manifest parity**: Every CLI subcommand registered in `cli.py` MUST have an entry in `TOOLKIT_COMMANDS` (`tools/esp-harness/src/esp_harness/commands/manifest.py`). `--json` mode must emit exactly one valid JSON document on stdout.

## Quality Gates (Run Before Every Commit)

```powershell
cd tools/esp-harness
.\.venv\Scripts\python.exe check_manifest.py
.\.venv\Scripts\ruff.exe check src tests
.\.venv\Scripts\mypy.exe src/esp_harness
cd ../..
.\tools\esp-harness\.venv\Scripts\python.exe -m pytest -q
```

## Bootstrapping a New ESP32 Consumer Project

- Display + LVGL app: `REQUIRES esp-harness-core esp-harness-util <board_bsp>` (or `esp-harness create <name>`).
- Headless / custom-renderer app (e.g. vehicle telemetry): `REQUIRES esp-harness-console esp-harness-ota esp-harness-nvs`.
- Put machine-local COM ports/MACs in gitignored `hardware.local.json`; keep `harness.json` portable.
