# AGENTS.md — esp-harness (v4.0.0)

`esp-harness` is a business-agnostic, AI-driven hardware-in-the-loop foundation (zero-UI microkernel, pluggable hardware capability plugins, reusable Board Packs, C components, and host Python CLI/pytest runtime) shared across headless and display ESP32 projects (`esp32-mos-mouse-test`, `esp32-vehicle-dashboard`, `esp32-agent-dashboard`, and future devices).

## Repository Layout

- `components/esp-harness-console/` — Zero-LVGL line-protocol console (`OK:` / `ERR:` / `EVT:` + `<TAG>_BEGIN/END` payloads, single-source tokenizer `harness/console_tokenize.h`, queued `ESP_LOG` ring buffer, raw binary stream handoff).
- `components/esp-harness-nvs/` — Zero-LVGL versioned CRC32 + generation CAS NVS store with non-destructive write-protection and readback verification (`harness/nvs_store.h`).
- `components/esp-harness-ota/` — Zero-LVGL dual-slot USB raw-stream OTA receiver (`harness/fw_update.h`).
- `components/esp-harness-probe/` — Zero-LVGL microsecond latency ring statistics & console telemetry (`harness/probe.h`).
- `components/esp-harness-hid/` — Zero-LVGL transport-agnostic USB/BLE HID mouse, wheel, click, and burst stimulus harness (`harness/hid.h`).
- `components/esp-harness-fb/` — Zero-LVGL, zero-PSRAM row-streaming RGB565LE framebuffer capture (`?dump`, `harness/fb_dump.h`) paired with the zero-Pillow `display-fb` plugin (`esp-harness fb-capture` + `fb-inspect`).
- `components/esp-harness-util/` — Zero-LVGL zero-malloc utilities (`harness/tiny_json.h`).
- `components/esp-harness-ui/` — Optional LVGL 9 UI layer (`display-lvgl` plugin: scene framework, overlays, `?stat`/`?dump`/`tap`/`swipe`, `apple_ease`, `spring`, `ui_motion`).
- `components/esp-harness-core/` — Compatibility meta-component requiring `esp-harness-console` + `esp-harness-ui`.
- `boards/` — Reusable self-contained Board Packs (`board.json` v2 + `sdkconfig.board` + optional BSP): `esp32_s3_touch_amoled_2_16`, `waveshare_amoled_1_75_b`, `waveshare_lcd_1_85c_v2`, `waveshare_s3_zero`, `esp32_s3_devkitc_dual_usb`.
- `sim-base/` — Board-agnostic host simulator stubs (`mock_bsp.{h,c}` + ESP-IDF header shims).
- `tools/esp-harness/` — Host Python microkernel CLI, plugin engine (`esp_harness.plugins`), pytest fixtures (`pytest11`), and importable library (`esp_harness`).
- `tools/release.py` — Cross-platform single-source version parity checker and release gate runner.

## Non-Negotiable Engineering Rules

1. **Zero-UI microkernel**: Core Python dependencies stay strictly `pyserial` only (no mandatory `Pillow`, LVGL, or display assumptions). Headless projects (`--profile headless`) must work without `Pillow` or LVGL.
2. **Zero-LVGL C boundary**: Never introduce `lvgl` or board BSP headers into `esp-harness-console`, `esp-harness-util`, `esp-harness-ota`, `esp-harness-nvs`, `esp-harness-probe`, `esp-harness-hid`, or `esp-harness-fb`.
3. **LVGL 9 locking**: Every LVGL API call (including `lv_async_call`) from non-LVGL tasks in `esp-harness-ui` MUST hold `bsp_display_lock((uint32_t)-1)` and release before blocking on any semaphore/I/O.
4. **Single-source tokenizer**: `components/esp-harness-console/include/harness/console_tokenize.h` and `tools/esp-harness/src/esp_harness/core/parser.py` MUST stay 1:1 (`pytest tools/esp-harness/tests/test_c_tokenizer_parity.py`).
5. **Serial & flash safety**: Always open ports via `esp_harness.core.serial_io.open_serial()` (`dtr=False, rts=False` before `open()`). Resolve ports via `esp_harness.core.ports.resolve_port()` with dynamic MAC/serial matching. Never hardcode `COM9` or Windows drive paths.
6. **CLI, plugin & manifest parity**: Every CLI subcommand registered in `cli.py` or a built-in plugin MUST appear in `TOOLKIT_COMMANDS` (`commands/manifest.py`). Verify with `check_manifest.py`.
7. **Single-source versioning**: Run `python tools/release.py --check` before tagging so `pyproject.toml`, every `components/*/idf_component.yml`, and `README.md` match.
8. **Mandatory framebuffer visual inspection for any display output**: Any firmware that draws pixels to a physical display (LVGL via `display-lvgl` OR raw `esp_lcd` status screen via `display-fb` / `esp-harness-fb`) MUST wire `?dump`, capture a real device PNG (`esp-harness fb-capture` or `esp-harness screenshot`), and visually inspect the rendered PNG before declaring display code ready. Serial logs and clean builds never prove display correctness.
9. **Stable USB identity & macOS accessory gate hygiene for HIL**: USB-HID test fixtures on macOS MUST keep a single fixed USB VID:PID during routine automated runs (gating VID/PID switching behind opt-in tests) so Apple Silicon macOS does not interrupt automation with `"Allow accessory to connect?"` modal dialogs.

## Quality Gates (Run Before Every Commit)

```bash
python tools/release.py --check --run-gates
```

## Bootstrapping Consumer Projects

- Headless / HID / CAN / test-fixture project: `esp-harness create <name> --profile headless --board esp32_s3_devkitc_dual_usb --caps usb-hid`
- Display + LVGL app: `esp-harness create <name> --profile display --board waveshare_amoled_1_75_b`
- Add new board hardware: `esp-harness board probe` -> `esp-harness board scaffold <board-id>`
- Add new capability plugin: `esp-harness plugin scaffold <cap-id> --register`
- Upgrade an existing consumer repo: `esp-harness upgrade --check` -> `esp-harness upgrade --apply`
