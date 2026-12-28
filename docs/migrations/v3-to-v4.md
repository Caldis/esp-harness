# Migration Guide: esp-harness v3 -> v4

This guide is agent-executable. Run from the consumer repository root.

## What Changed in v4.0.0

1. Zero-UI microkernel: `esp-harness` core requires only `pyserial`. `Pillow` moved to optional extra `esp-harness[display]`.
2. Pluggable hardware capability plugins: `display-lvgl` (`screenshot`, `tap`, `sim`, `pixel-compare`), `audio`, `usb-hid` (`hid`), `can-bus` (`can`), `bench-perf` (`bench`, `perf-compare`).
3. Declarative `harness.json` v2 (`schema: "esp-harness-project/v2"`): adds `profile` (`headless` | `display` | `multi-role`), `harness.min_version`, `capabilities`, `plugins`, `roles`, `endpoints`, `verify`, and `git_hygiene`.
4. Built-in reusable Board Packs under `boards/` (`waveshare_amoled_1_75_b`, `waveshare_lcd_1_85c_v2`, `waveshare_s3_zero`, `esp32_s3_devkitc_dual_usb`, `esp32_s3_touch_amoled_2_16`).
5. Core safety & speed tooling promoted: `fast_flash`, `device_claim`, TTL `board_lock`, multi-endpoint `hardware_registry`, `usb_recovery`, `git_hygiene`, `build_identity`, `perf_ledger`, `pixel_compare`, `win_console`, and `pytest11` fixtures.

## Automated Upgrade Procedure

1. Inspect required changes without modifying files:
   ```bash
   esp-harness upgrade --check --json
   esp-harness upgrade --dry-run
   ```
2. Apply `harness.json` migration to `esp-harness-project/v2`:
   ```bash
   esp-harness upgrade --apply
   ```
3. Replace any legacy `ESP_HARNESS_TOOLKIT` / `esp32-harness-toolkit` path lookups with `ESP_HARNESS_ROOT` (default sibling `../esp-harness`) or `ESP_HARNESS_DEV_ROOT` (temporary local override).
4. Pin `esp-harness` version in `harness.json` (`harness.min_version: "4.0.0"`) and verify environment health:
   ```bash
   esp-harness doctor --json
   esp-harness manifest --no-device --json
   ```
5. Run the consumer project's host unit tests and `esp-harness git-hygiene --production-gate`.
