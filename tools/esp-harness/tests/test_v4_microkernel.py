"""Comprehensive v4.0 microkernel, plugin, board-pack, C-component, and headless proof tests."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from esp_harness import __version__
from esp_harness.commands.create import run_create
from esp_harness.commands.upgrade import plan_upgrade
from esp_harness.core import (
    board_lock,
    board_packs,
    build_identity,
    device_claim,
    fast_flash,
    git_hygiene,
    hardware_registry,
    perf_ledger,
    pixel_compare,
    usb_recovery,
    win_console,
)
from esp_harness.core.config import SCHEMA_V2, load_config, version_satisfies

MONOREPO_ROOT = Path(__file__).resolve().parents[3]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_synced_repo(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    repo = tmp_path / "work"
    _git(tmp_path, "init", "--bare", str(bare))
    _git(tmp_path, "init", str(repo))
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "checkout", "-b", "master")
    (repo / "main").mkdir()
    (repo / "main" / "app.c").write_text("int main(void){return 0;}\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "master")
    return repo, bare


def test_headless_mos_mouse_project_end_to_end(tmp_path: Path, esp_harness):
    """Litmus test: host a pure headless `esp32-mos-mouse-test` project with zero LVGL/display noise."""
    target = tmp_path / "esp32-mos-mouse-test"
    rc = run_create(
        "esp32-mos-mouse-test",
        target,
        board="esp32_s3_devkitc_dual_usb",
        port="",
        profile="headless",
        capabilities=["usb-hid"],
    )
    assert rc == 0

    cfg = load_config(target)
    assert cfg is not None
    assert cfg.schema == SCHEMA_V2
    assert cfg.is_headless() is True
    assert cfg.has_capability("usb-hid") is True
    assert cfg.has_capability("display-lvgl") is False
    assert cfg.endpoints.get("aux", {}).get("usb_otg", {}).get("transport") == "usb_otg"
    assert (target / "AGENTS.md").is_file()
    assert (target / "tests" / "test_smoke.py").is_file()
    assert not (target / "main" / "scenes").exists()

    main_c = (target / "main" / "esp32_mos_mouse_test_main.c").read_text(encoding="utf-8")
    assert "lvgl" not in main_c.lower()
    assert "harness/hid.h" in main_c
    assert "harness/probe.h" in main_c

    # 1. Manifest in headless project exposes ONLY core + usb-hid in active_commands (no display/audio noise!)
    m_rc, m_payload, m_err = esp_harness("manifest", "--no-device", "--project", str(target))
    assert m_rc == 0, m_err
    assert m_payload is not None
    active_names = {c["name"] for c in m_payload["active_commands"]}
    assert "hid" in active_names
    assert "verify" in active_names
    assert "screenshot" not in active_names
    assert "audio" not in active_names
    assert "tap" not in active_names
    assert "sim" not in active_names

    # 2. Calling a disabled plugin command inside this headless project fails cleanly with PLUGIN_DISABLED (13)
    proc = subprocess.run(
        [sys.executable, "-m", "esp_harness", "screenshot", "--json"],
        cwd=str(target),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 13
    err_doc = json.loads(proc.stdout)
    assert err_doc["ok"] is False
    assert "display-lvgl" in err_doc["error"]

    # 3. Headless `verify` executes pytest smoke test cleanly without touching any serial port or Pillow
    v_rc, v_payload, v_err = esp_harness("verify", "--project", str(target))
    assert v_rc == 0, f"verify failed: {v_err}\n{v_payload}"
    assert v_payload is not None and v_payload["status"] == "pass"

    # 4. Scaffold & auto-register a brand-new local hardware capability plugin and see it in manifest
    p_rc, p_payload, p_err = esp_harness(
        "plugin", "scaffold", "rotary-encoder", "--register", "--project", str(target)
    )
    assert p_rc == 0, p_err
    assert p_payload is not None and p_payload["registered"] is True

    m2_rc, m2_payload, _ = esp_harness("manifest", "--no-device", "--project", str(target))
    assert m2_rc == 0 and m2_payload is not None
    assert "rotary-encoder" in {c["name"] for c in m2_payload["active_commands"]}


def test_board_packs_list_show_and_scaffold(tmp_path: Path, esp_harness):
    packs = board_packs.list_board_packs()
    ids = {p.board_id for p in packs}
    assert {
        "esp32_s3_touch_amoled_2_16",
        "waveshare_amoled_1_75_b",
        "waveshare_lcd_1_85c_v2",
        "waveshare_s3_zero",
        "esp32_s3_devkitc_dual_usb",
    } <= ids

    rc, payload, err = esp_harness(
        "board", "scaffold", "custom_hid_dongle", "--dual-usb", "--flash-mb", "8", "--dir", str(tmp_path)
    )
    assert rc == 0, err
    assert payload is not None
    bp = board_packs.get_board_pack("custom_hid_dongle", project_dir=tmp_path.parent)
    # Also load directly via project_dir whose `boards/` holds it
    proj = tmp_path / "proj"
    board_packs.scaffold_board_pack(proj / "boards" / "my_sensor_board", "my_sensor_board", dual_usb=True)
    loaded = board_packs.get_board_pack("my_sensor_board", project_dir=proj)
    assert loaded is not None
    assert loaded.endpoints["aux"]["usb_otg"]["transport"] == "usb_otg"
    assert bp is None or bp.board_id == "custom_hid_dongle"


def test_device_claims_and_priority_preemption(tmp_path: Path):
    cdir = tmp_path / "claims"
    wb = device_claim.claim_device("dev1", holder="workbench", reason="live ui", kind="workbench", directory=cdir)
    assert wb["token"]

    # Equal priority blocked
    with pytest.raises(device_claim.DeviceClaimConflict):
        device_claim.claim_device("dev1", holder="wb2", reason="rival", kind="workbench", directory=cdir)

    # Higher priority (`development`) preempts `workbench`
    dev = device_claim.claim_device("dev1", holder="agent", reason="flash", kind="development", directory=cdir)
    assert dev["token"] != wb["token"]

    # Missing/wrong token fails closed
    with pytest.raises(device_claim.DeviceClaimConflict):
        device_claim.require_claim("dev1", token="wrong", directory=cdir)

    info = device_claim.require_claim("dev1", token=dev["token"], directory=cdir)
    assert info["holder"] == "agent" and "token" not in info

    rel = device_claim.release_device("dev1", token=dev["token"], directory=cdir)
    assert rel["released"] is True
    assert device_claim.list_claims(directory=cdir) == []


def test_board_lock_ttl_lease_rejects_mismatch_and_expiry(tmp_path: Path):
    lease = board_lock.hold_lease("gauge", holder="agent", purpose="multi-step", ttl_seconds=60, root=tmp_path)
    assert board_lock.lease_status("gauge", root=tmp_path)["active"] is True

    # Without lease_id, must be blocked by active lease
    with pytest.raises(board_lock.BoardReserved):
        with board_lock.board_lock("gauge", root=tmp_path):
            pass

    # With valid lease_id, succeeds
    with board_lock.board_lock("gauge", root=tmp_path, lease_id=lease["lease_id"]):
        pass

    # With wrong lease_id, fails closed
    with pytest.raises(board_lock.BoardReserved):
        with board_lock.board_lock("gauge", root=tmp_path, lease_id="bad-id"):
            pass

    assert board_lock.release_lease("gauge", lease_id=lease["lease_id"], root=tmp_path) is True


def test_multi_endpoint_hardware_registry_and_parity(tmp_path: Path):
    b1 = hardware_registry.BoardBinding(
        name="mouse-1",
        board="esp32_s3_devkitc_dual_usb",
        mac="AA:BB:CC:DD:EE:01",
        flash_endpoint=hardware_registry.EndpointSpec(kind="usb_uart", port="/dev/cu.usbserial-10"),
        console_endpoint=hardware_registry.EndpointSpec(kind="usb_uart", port="/dev/cu.usbserial-10"),
        aux_endpoints={"hid": hardware_registry.EndpointSpec(kind="usb_hid", vid="0x303A", pid="0x4004")},
        last_firmware={"profile": "production", "artifact_sha256": "aaa111"},
    )
    b2 = hardware_registry.BoardBinding(
        name="mouse-2",
        board="esp32_s3_devkitc_dual_usb",
        mac="AA:BB:CC:DD:EE:02",
        port="/dev/cu.usbserial-11",
        last_firmware={"profile": "development", "artifact_sha256": "bbb222"},
    )
    hardware_registry.save_binding(tmp_path, b1, schema=hardware_registry.SCHEMA_V2)
    hardware_registry.save_binding(tmp_path, b2, set_default=False, schema=hardware_registry.SCHEMA_V2)

    assert hardware_registry.lookup_local_port(device="mouse-1", endpoint="flash", project_dir=tmp_path) == "/dev/cu.usbserial-10"
    bindings = hardware_registry.list_bindings(tmp_path)
    parity = hardware_registry.compute_firmware_parity(bindings)
    assert parity["consistent"] is False
    assert len(parity["mismatches"]) == 1


def test_git_hygiene_role_scoping_ahead_behind_and_dev_root(tmp_path: Path, monkeypatch):
    repo, _ = _init_synced_repo(tmp_path)
    monkeypatch.delenv("ESP_HARNESS_DEV_ROOT", raising=False)

    gate_ok = git_hygiene.check_production_gate(repo, ["default"])
    assert gate_ok["ok"] is True

    # Unrelated docs edit does NOT block default firmware role
    (repo / "docs" / "note.md").write_text("edited\n", encoding="utf-8")
    assert git_hygiene.check_production_gate(repo, ["default"])["ok"] is True

    # Firmware input edit blocks production gate unless overridden
    (repo / "main" / "app.c").write_text("int main(void){return 1;}\n", encoding="utf-8")
    blocked = git_hygiene.check_production_gate(repo, ["default"])
    assert blocked["ok"] is False and blocked["error_code"] == "git_dirty_production_blocked"
    assert git_hygiene.check_production_gate(repo, ["default"], allow_dirty=True)["override"] is True

    # Dirty ESP_HARNESS_DEV_ROOT blocks production delivery
    monkeypatch.setenv("ESP_HARNESS_DEV_ROOT", str(repo))
    _git(repo, "checkout", "--", "main/app.c")
    dev_blocked = git_hygiene.check_production_gate(repo, ["default"])
    assert dev_blocked["ok"] is False
    assert any("ESP_HARNESS_DEV_ROOT" in b for b in dev_blocked["blockers"])

    # Guard shell check blocks destructive git commands
    ok, rule, _ = git_hygiene.check_shell_command_safety("git push --force origin master")
    assert ok is False and rule == "git_force_push_main"


def test_perf_ledger_condition_mismatch_and_regression():
    baseline = {
        "conditions": {
            "usb-hid-1000hz": {
                "match": {"transport": "usb_hid", "poll_hz": 1000},
                "metrics": {
                    "p95_us": {"path": "latency.p95_us", "direction": "lower_is_better", "baseline": 1200, "max_regression_pct": 15},
                },
            }
        }
    }
    # Matching & within threshold -> rc 0
    rc0, _ = perf_ledger.compare_against_baseline(
        {"transport": "usb_hid", "poll_hz": 1000, "latency": {"p95_us": 1250}}, baseline
    )
    assert rc0 == 0

    # Condition mismatch -> rc 3 (refuses apples-to-oranges)
    rc3, rep3 = perf_ledger.compare_against_baseline(
        {"transport": "ble_hid", "poll_hz": 125, "latency": {"p95_us": 1000}}, baseline, condition="usb-hid-1000hz"
    )
    assert rc3 == 3 and rep3["self_check"] == "mismatch"

    # Real regression -> rc 4
    rc4, rep4 = perf_ledger.compare_against_baseline(
        {"transport": "usb_hid", "poll_hz": 1000, "latency": {"p95_us": 2000}}, baseline
    )
    assert rc4 == 4 and len(rep4["regressions"]) == 1


def test_pixel_compare_fast_flash_usb_recovery_build_id_and_upgrade(tmp_path: Path):
    # pixel_compare hash-identical without touching Pillow
    f1 = tmp_path / "a.png"
    f2 = tmp_path / "b.png"
    f1.write_bytes(b"same-bytes")
    f2.write_bytes(b"same-bytes")
    res = pixel_compare.compare_pixels(f1, f2)
    assert res["ok"] is True and res["compared"] == 1

    # fast_flash arg parsing + sector ratio
    parsed = fast_flash.parse_flash_plan_args(
        ["--chip", "esp32s3", "write-flash", "--flash-mode", "dio", "0x10000", "app.bin"]
    )
    assert parsed["pairs"] == [(0x10000, "app.bin")]
    ratio, matched, total = fast_flash.sector_match_ratio(b"\x01" * 8192, b"\x01" * 4096 + b"\x02" * 4096)
    assert (matched, total) == (1, 2) and ratio == pytest.approx(0.5)

    # usb_recovery mocked single-handle sequence
    class FakeConn:
        closed = False
        def close(self):
            self.closed = True

    class FakeROM:
        def __init__(self, conn):
            self.conn = conn
        def connect(self, mode="no-reset", attempts=1):
            assert mode == "no-reset" and attempts == 1
        def read_mac(self):
            return (0x90, 0x70, 0x69, 0xFE, 0xA1, 0x80)

    rec = usb_recovery.recover_usb_jtag(
        "/dev/cu.test",
        expected_mac="90:70:69:fe:a1:80",
        sleep=lambda _: None,
        serial_opener=lambda *a, **kw: FakeConn(),
        backend_loader=lambda: (lambda conn: None, FakeROM),
    )
    assert rec["ok"] is True and rec["mac_match"] is True and rec["writes_flash"] is False

    # build_identity blocks stale failed build
    bdir = tmp_path / "build"
    build_identity.write_build_manifest(bdir, project_dir=tmp_path, ok=False)
    valid, err, _ = build_identity.check_artifact_valid(bdir)
    assert valid is False and err is not None

    # win_console pure adjust
    adj = win_console.adjust({"stdin": None, "stdout": None, "stderr": None})
    assert "creationflags" in adj

    # upgrade detects & migrates v1 harness.json cleanly
    legacy = tmp_path / "legacy_proj"
    legacy.mkdir()
    (legacy / "harness.json").write_text(
        json.dumps(
            {
                "name": "esp32-agent-dashboard",
                "version": "2.9.0",
                "board": "esp32_s3_touch_amoled_2_16",
                "port": "",
                "modules": {"scenes": True, "console": True},
                "agent": {"bootstrap": "esp-harness manifest --json", "verify": "esp-harness verify", "cycle": ["build", "flash", "verify"]},
            }
        ),
        encoding="utf-8",
    )
    plan = plan_upgrade(legacy, target_version=__version__)
    assert plan["needs_upgrade"] is True
    assert any(f["kind"] == "schema_upgrade" for f in plan["findings"])
    # Verify single-pass idempotency: writing plan["after_text"] yields zero diff on next check.
    (legacy / "harness.json").write_text(plan["after_text"], encoding="utf-8")
    plan2 = plan_upgrade(legacy, target_version=__version__)
    assert plan2["needs_upgrade"] is False and plan2["diff"] == ""
    assert version_satisfies(__version__, "4.0.0") is True


def test_c_components_nvs_probe_hid_compile_and_run_on_host(tmp_path: Path):
    """Compile and execute zero-LVGL C components (`nvs_store`, `probe`, `hid`) with host C compiler."""
    cc = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("No host C compiler on PATH")

    # 1. esp-harness-nvs: verify_blob protects newer future schema & detects CRC corruption
    nvs_dir = MONOREPO_ROOT / "components" / "esp-harness-nvs"
    nvs_driver = tmp_path / "test_nvs.c"
    nvs_driver.write_text(
        r'''
#include <stdio.h>
#include <string.h>
#include "harness/nvs_store.h"
int main(void) {
    uint8_t blob[sizeof(harness_nvs_hdr_t) + 8];
    uint8_t payload[8] = {1,2,3,4,5,6,7,8};
    harness_nvs_hdr_t hdr = {
        .magic = HARNESS_NVS_MAGIC, .schema_ver = 5, .reserved = 0,
        .generation = 7, .payload_len = 8, .crc32 = harness_nvs_crc32(payload, 8)
    };
    memcpy(blob, &hdr, sizeof(hdr));
    memcpy(blob + sizeof(hdr), payload, 8);
    harness_nvs_info_t info;
    if (harness_nvs_verify_blob(blob, sizeof(blob), 3, 8, &info) != HARNESS_NVS_SCHEMA_NEWER) return 1;
    if (!info.write_protected) return 2;
    if (harness_nvs_verify_blob(blob, sizeof(blob), 5, 8, &info) != HARNESS_NVS_OK) return 3;
    if (info.write_protected) return 4;
    blob[sizeof(hdr)] ^= 0xFF;
    if (harness_nvs_verify_blob(blob, sizeof(blob), 5, 8, &info) != HARNESS_NVS_CORRUPTED) return 5;
    if (!info.write_protected) return 6;
    puts("NVS_V4_OK");
    return 0;
}
''',
        encoding="utf-8",
    )
    stub_inc = tmp_path / "stub_inc"
    stub_inc.mkdir()
    (stub_inc / "esp_err.h").write_text("typedef int esp_err_t;\n#define ESP_OK 0\n", encoding="utf-8")
    exe_nvs = tmp_path / "test_nvs"
    p = subprocess.run(
        [cc, "-std=c11", "-Wall", "-Wextra", f"-I{stub_inc}", f"-I{nvs_dir / 'include'}",
         str(nvs_driver), str(nvs_dir / "src" / "nvs_store.c"), "-o", str(exe_nvs)],
        capture_output=True, text=True,
    )
    assert p.returncode == 0, p.stderr
    r = subprocess.run([str(exe_nvs)], capture_output=True, text=True)
    assert r.returncode == 0 and "NVS_V4_OK" in r.stdout

    # 2. esp-harness-probe + esp-harness-hid
    probe_dir = MONOREPO_ROOT / "components" / "esp-harness-probe"
    hid_dir = MONOREPO_ROOT / "components" / "esp-harness-hid"
    ph_driver = tmp_path / "test_probe_hid.c"
    ph_driver.write_text(
        r'''
#include <stdio.h>
#include <string.h>
#include "harness/probe.h"
#include "harness/hid.h"

static int s_scroll_sum = 0;
static int s_delays = 0;
static bool fake_mounted(void *ctx) { (void)ctx; return true; }
static bool fake_send(void *ctx, uint8_t b, int8_t dx, int8_t dy, int8_t wh, int8_t pan) {
    (void)ctx; (void)b; (void)dx; (void)dy; (void)pan;
    s_scroll_sum += wh;
    return true;
}
static void fake_delay(void *ctx, uint32_t ms) { (void)ctx; s_delays += (int)ms; }

int main(void) {
    harness_probe_t p;
    harness_probe_init(&p);
    for (uint32_t i = 1; i <= 20; ++i) harness_probe_record(&p, i * 100);
    harness_probe_stats_t st;
    harness_probe_stats(&p, &st);
    if (st.count != 20 || st.min_us != 100 || st.max_us != 2000 || st.p95_us != 1900) return 10;

    harness_hid_backend_t be = {
        .is_mounted = fake_mounted, .send_mouse = fake_send, .delay_ms = fake_delay,
        .ctx = NULL, .transport_name = "mock_usb"
    };
    harness_hid_set_backend(&be);
    char reply[256];
    const char *argv[] = {"hid", "burst", "5", "-2", "16"};
    if (harness_hid_exec(5, argv, reply, sizeof(reply)) != ESP_OK) return 20;
    if (s_scroll_sum != -10 || s_delays != 64) return 21;
    harness_hid_stats_t hst;
    harness_hid_get_stats(&hst);
    if (hst.reports_sent != 5 || hst.bursts_sent != 1) return 22;
    puts("PROBE_HID_V4_OK");
    return 0;
}
''',
        encoding="utf-8",
    )
    exe_ph = tmp_path / "test_ph"
    p2 = subprocess.run(
        [cc, "-std=c11", "-Wall", "-Wextra",
         f"-I{probe_dir / 'include'}", f"-I{hid_dir / 'include'}",
         str(ph_driver), str(probe_dir / "src" / "probe.c"), str(hid_dir / "src" / "hid_console.c"),
         "-o", str(exe_ph)],
        capture_output=True, text=True,
    )
    assert p2.returncode == 0, p2.stderr
    r2 = subprocess.run([str(exe_ph)], capture_output=True, text=True)
    assert r2.returncode == 0 and "PROBE_HID_V4_OK" in r2.stdout


def test_release_version_parity():
    res = subprocess.run(
        [sys.executable, str(MONOREPO_ROOT / "tools" / "release.py"), "--check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_dual_usb_board_packs_enable_uart_console_transport(tmp_path: Path):
    """Dual-USB boards must route esp-harness-console to UART0 so USB-OTG stays free for TinyUSB HID."""
    builtin_sdk = (MONOREPO_ROOT / "boards" / "esp32_s3_devkitc_dual_usb" / "sdkconfig.board").read_text(encoding="utf-8")
    assert "CONFIG_HARNESS_CONSOLE_TRANSPORT_UART=y" in builtin_sdk
    assert "CONFIG_HARNESS_CONSOLE_UART_NUM=0" in builtin_sdk

    out_dir = tmp_path / "custom_dual"
    board_packs.scaffold_board_pack(out_dir, "custom_dual", dual_usb=True)
    gen_sdk = (out_dir / "sdkconfig.board").read_text(encoding="utf-8")
    assert "CONFIG_HARNESS_CONSOLE_TRANSPORT_UART=y" in gen_sdk
    assert "CONFIG_HARNESS_CONSOLE_UART_NUM=0" in gen_sdk


def test_hid_extended_buttons_hold_and_16bit_on_host_compiler(tmp_path: Path):
    """Compile and execute upgraded esp-harness-hid (8 buttons, down/up/release/buttons, 16-bit ext, stop)."""
    cc = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("No host C compiler on PATH")

    hid_dir = MONOREPO_ROOT / "components" / "esp-harness-hid"
    driver = tmp_path / "test_hid_ext.c"
    driver.write_text(
        r'''
#include <stdio.h>
#include <string.h>
#include "harness/hid.h"

static uint8_t s_last_btn = 0;
static int16_t s_last_dx = 0;
static int16_t s_last_dy = 0;
static int16_t s_last_wheel = 0;
static int s_calls = 0;

static bool fake_mounted(void *ctx) { (void)ctx; return true; }
static bool fake_send_ext(void *ctx, uint8_t b, int16_t dx, int16_t dy, int16_t wh, int16_t pan) {
    (void)ctx; (void)pan;
    s_last_btn = b;
    s_last_dx = dx;
    s_last_dy = dy;
    s_last_wheel = wh;
    s_calls++;
    return true;
}

int main(void) {
    harness_hid_reset_stats();
    harness_hid_backend_t be = {
        .is_mounted = fake_mounted,
        .send_mouse = NULL,
        .send_mouse_ext = fake_send_ext,
        .delay_ms = NULL,
        .ctx = NULL,
        .transport_name = "tinyusb_ext"
    };
    harness_hid_set_backend(&be);
    char reply[256];

    // Hold Back (0x08) + Forward (0x10) chord
    const char *a1[] = {"hid", "down", "back"};
    if (harness_hid_exec(3, a1, reply, sizeof(reply)) != ESP_OK || s_last_btn != 0x08) return 1;
    const char *a2[] = {"hid", "down", "forward"};
    if (harness_hid_exec(3, a2, reply, sizeof(reply)) != ESP_OK || s_last_btn != 0x18) return 2;

    // 16-bit move and scroll preserve held side buttons
    const char *a3[] = {"hid", "move", "1024", "-512"};
    if (harness_hid_exec(4, a3, reply, sizeof(reply)) != ESP_OK) return 3;
    if (s_last_btn != 0x18 || s_last_dx != 1024 || s_last_dy != -512) return 4;

    const char *a4[] = {"hid", "scroll", "-3", "2"};
    if (harness_hid_exec(4, a4, reply, sizeof(reply)) != ESP_OK) return 5;
    if (s_last_btn != 0x18 || s_last_wheel != -3) return 6;

    // Release Back only -> Forward (0x10) remains held
    const char *a5[] = {"hid", "up", "back"};
    if (harness_hid_exec(3, a5, reply, sizeof(reply)) != ESP_OK || s_last_btn != 0x10) return 7;

    // Raw bitmask + release all
    const char *a6[] = {"hid", "buttons", "0x15"};
    if (harness_hid_exec(3, a6, reply, sizeof(reply)) != ESP_OK || s_last_btn != 0x15) return 8;
    const char *a7[] = {"hid", "release"};
    if (harness_hid_exec(2, a7, reply, sizeof(reply)) != ESP_OK || s_last_btn != 0x00) return 9;

    // Stop command succeeds cleanly
    const char *a8[] = {"hid", "stop"};
    if (harness_hid_exec(2, a8, reply, sizeof(reply)) != ESP_OK) return 10;

    harness_hid_stats_t st;
    harness_hid_get_stats(&st);
    if (st.buttons_mask != 0 || st.burst_active) return 11;
    puts("HID_EXT_OK");
    return 0;
}
''',
        encoding="utf-8",
    )
    exe = tmp_path / "test_hid_ext"
    p = subprocess.run(
        [cc, "-std=c11", "-Wall", "-Wextra", f"-I{hid_dir / 'include'}",
         str(driver), str(hid_dir / "src" / "hid_console.c"), "-o", str(exe)],
        capture_output=True, text=True,
    )
    assert p.returncode == 0, p.stderr
    r = subprocess.run([str(exe)], capture_output=True, text=True)
    assert r.returncode == 0 and "HID_EXT_OK" in r.stdout


def test_usb_hid_plugin_commands_and_burst_timeout_scaling():
    import argparse
    from esp_harness.plugins import usb_hid

    assert usb_hid.build_hid_command(argparse.Namespace(hid_sub="down", button="back")) == "hid down back"
    assert usb_hid.build_hid_command(argparse.Namespace(hid_sub="up", button="forward")) == "hid up forward"
    assert usb_hid.build_hid_command(argparse.Namespace(hid_sub="release")) == "hid release"
    assert usb_hid.build_hid_command(argparse.Namespace(hid_sub="buttons", mask="0x18")) == "hid buttons 0x18"
    assert usb_hid.build_hid_command(argparse.Namespace(hid_sub="stop")) == "hid stop"
    assert (
        usb_hid.build_hid_command(
            argparse.Namespace(hid_sub="burst", count=500, delta=-1, interval_ms=20, async_mode=True)
        )
        == "hid burst 500 -1 20 async"
    )
    # Sync 10s burst scales timeout above 5s default; async keeps base 5s
    sync_ns = argparse.Namespace(hid_sub="burst", count=500, delta=-1, interval_ms=20, async_mode=False, timeout=5.0)
    async_ns = argparse.Namespace(hid_sub="burst", count=500, delta=-1, interval_ms=20, async_mode=True, timeout=5.0)
    assert usb_hid.effective_hid_timeout(sync_ns) >= 13.0
    assert usb_hid.effective_hid_timeout(async_ns) == 5.0


def test_multi_endpoint_live_match_and_claim_enforcement(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from esp_harness.core import ports as ports_mod

    # 1. Live MAC match overrides stale static cached port; endpoint routes flash vs console
    b = hardware_registry.BoardBinding(
        name="devkit",
        board="esp32_s3_devkitc_dual_usb",
        mac="B8:1F:3F:CF:86:F4",
        port="/dev/cu.stale",
        flash_endpoint=hardware_registry.EndpointSpec(kind="usb_uart", port="/dev/cu.flash-static"),
        console_endpoint=hardware_registry.EndpointSpec(kind="usb_uart", port="/dev/cu.console-static"),
    )
    hardware_registry.save_binding(tmp_path, b, schema=hardware_registry.SCHEMA_V2)

    fake_live = [SimpleNamespace(port="/dev/cu.usbmodem101", serial_number="B8:1F:3F:CF:86:F4", location="1048576")]
    monkeypatch.setattr(ports_mod, "list_all_ports", lambda: fake_live)
    resolved, rc = ports_mod.resolve_port(None, board="esp32_s3_devkitc_dual_usb", endpoint="flash", project_dir=tmp_path)
    assert rc == 0 and resolved == "/dev/cu.usbmodem101"

    # Without live port match, endpoint selects flash vs console static port separately
    monkeypatch.setattr(ports_mod, "list_all_ports", lambda: [])
    f_port, _ = ports_mod.resolve_port(None, board="esp32_s3_devkitc_dual_usb", endpoint="flash", project_dir=tmp_path)
    c_port, _ = ports_mod.resolve_port(None, board="esp32_s3_devkitc_dual_usb", endpoint="console", project_dir=tmp_path)
    assert f_port == "/dev/cu.flash-static"
    assert c_port == "/dev/cu.console-static"

    # 2. enforce_if_claimed allows unclaimed devices, blocks claimed without token, allows with token
    cdir = tmp_path / "claims"
    assert device_claim.enforce_if_claimed(["devkit"], directory=cdir) is None
    rec = device_claim.claim_device("devkit", holder="ci", reason="hil", directory=cdir)
    with pytest.raises(device_claim.DeviceClaimConflict):
        device_claim.enforce_if_claimed(["devkit"], directory=cdir)
    ok_info = device_claim.enforce_if_claimed(["devkit"], token=rec["token"], directory=cdir)
    assert ok_info is not None and ok_info["holder"] == "ci"


def test_fast_flash_load_idf_flash_plan_and_pytest_persistent_fixture(tmp_path: Path):
    from esp_harness import pytest_plugin

    bdir = tmp_path / "build"
    (bdir / "bootloader").mkdir(parents=True)
    (bdir / "bootloader" / "bootloader.bin").write_bytes(b"BOOT")
    (bdir / "app.bin").write_bytes(b"APPBINARY")
    (bdir / "flasher_args.json").write_text(
        json.dumps(
            {
                "write_flash_args": ["--flash_mode", "dio", "--flash_size", "16MB", "--flash_freq", "80m"],
                "flash_files": {"0x10000": "app.bin", "0x0": "bootloader/bootloader.bin"},
                "extra_esptool_args": {"chip": "esp32s3", "before": "default_reset", "after": "hard_reset"},
            }
        ),
        encoding="utf-8",
    )
    plan = fast_flash.load_idf_flash_plan(bdir)
    assert plan is not None
    parsed = fast_flash.parse_flash_plan_args(plan["args"])
    assert parsed["chip"] == "esp32s3"
    assert parsed["flash_size"] == "16MB"
    assert parsed["pairs"] == [(0x0, "bootloader/bootloader.bin"), (0x10000, "app.bin")]
    assert "app.bin" in plan["image_sha256"]

    assert hasattr(pytest_plugin, "harness_persistent_session")


def test_esp_harness_fb_c_component_and_display_fb_stdlib_png(tmp_path: Path):
    """Compile and execute zero-LVGL `esp-harness-fb`, plus verify zero-Pillow stdlib PNG & band diagnostics."""
    from esp_harness.plugins import display_fb

    # 1. Pure-stdlib PNG writer + band analyzer (3 distinct non-overlapping horizontal text bands)
    w, h = 64, 48
    raw = bytearray(w * h * 2)
    for y in (8, 9, 10, 22, 23, 24, 36, 37, 38):
        for x in range(16, 48):
            off = (y * w + x) * 2
            raw[off] = 0xFF
            raw[off + 1] = 0xFF
    rgb = display_fb.rgb565le_to_rgb888(bytes(raw), w, h)
    png_path = tmp_path / "fb_test.png"
    sha = display_fb.write_png_rgb888(png_path, w, h, rgb)
    assert len(sha) == 64
    blob = png_path.read_bytes()
    assert blob.startswith(b"\x89PNG\r\n\x1a\n") and b"IHDR" in blob and b"IEND" in blob

    diag = display_fb.analyze_rgb888(rgb, w, h)
    assert diag["non_black_pixels"] == 9 * 32
    assert diag["horizontal_band_count"] == 3
    assert diag["content_bbox"] == [16, 8, 47, 38]

    # 2. Host C compile + execution of components/esp-harness-fb/src/fb_dump.c
    cc = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
    if cc is None:
        return
    fb_dir = MONOREPO_ROOT / "components" / "esp-harness-fb"
    driver = tmp_path / "test_fb.c"
    driver.write_text(
        r'''
#include <stdio.h>
#include <string.h>
#include "harness/fb_dump.h"

static bool fake_size(void *ctx, uint16_t *w, uint16_t *h) {
    (void)ctx; *w = 360; *h = 360; return true;
}
static bool fake_row(void *ctx, uint16_t y, uint16_t *out, uint16_t w) {
    (void)ctx;
    uint16_t color = (y >= 160 && y < 200) ? 0xFFFFu : 0x0000u;
    for (uint16_t x = 0; x < w; ++x) out[x] = color;
    return true;
}
int main(void) {
    harness_fb_provider_t p = { .get_size = fake_size, .read_row = fake_row, .ctx = NULL };
    harness_fb_set_provider(&p);
    uint16_t pixels[90 * 90];
    uint16_t ow = 0, oh = 0;
    if (!harness_fb_capture_rgb565(90, &ow, &oh, pixels, 90 * 90)) return 1;
    if (ow != 90 || oh != 90) return 2;
    if (pixels[0] != 0x0000u || pixels[45 * 90 + 45] != 0xFFFFu) return 3;
    puts("FB_DUMP_OK");
    return 0;
}
''',
        encoding="utf-8",
    )
    exe = tmp_path / "test_fb"
    comp = subprocess.run(
        [cc, "-std=c11", "-Wall", "-Wextra", f"-I{fb_dir / 'include'}",
         str(driver), str(fb_dir / "src" / "fb_dump.c"), "-o", str(exe)],
        capture_output=True, text=True,
    )
    assert comp.returncode == 0, comp.stderr
    run = subprocess.run([str(exe)], capture_output=True, text=True)
    assert run.returncode == 0 and "FB_DUMP_OK" in run.stdout


def test_flash_auto_handoff_from_custom_tinyusb_vid(monkeypatch):
    """Verify `flash` sends `?bootloader` and waits for Tier A `0x303A` on custom-VID TinyUSB ports."""
    from esp_harness.commands import flash as flash_cmd
    from esp_harness.core import console_session, ports as ports_mod
    from esp_harness.output import Output

    calls: list[str] = []
    scan_idx = {"n": 0}
    custom_port = ports_mod.PortInfo(
        port="/dev/cu.usbmodem101", description="Mos Bench", vid=0x046D, pid=0xBEE2,
        serial_number="B8:1F:3F:CF:86:F4", manufacturer="Logitech", product="Mos Bench",
        location=None, hwid="USB", tier="unknown", chip_guess=None,
    )
    rom_port = ports_mod.PortInfo(
        port="/dev/cu.usbmodem102", description="USB JTAG/serial", vid=0x303A, pid=0x1001,
        serial_number="B8:1F:3F:CF:86:F4", manufacturer="Espressif", product="USB JTAG",
        location=None, hwid="USB", tier="A", chip_guess="USB-Serial/JTAG",
    )

    def fake_list_all():
        scan_idx["n"] += 1
        return [custom_port] if scan_idx["n"] == 1 else [rom_port]

    class FakeResp:
        ok = True

    class FakeSession:
        def __init__(self, port, baud=115200):
            self.port = port
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def send(self, cmd, timeout=2.0):
            calls.append(cmd)
            return FakeResp()

    monkeypatch.setattr(ports_mod, "list_all_ports", fake_list_all)
    monkeypatch.setattr(console_session, "ConsoleSession", FakeSession)
    monkeypatch.setattr(flash_cmd.time, "sleep", lambda _s: None)

    out = Output(json_mode=True)
    new_port = flash_cmd._prepare_tinyusb_bootloader_if_needed("/dev/cu.usbmodem101", output=out, wait_timeout=1.0)
    assert calls == ["?bootloader"]
    assert new_port == "/dev/cu.usbmodem102"


def test_session_handle_context_manager_does_not_spawn_duplicate_reader():
    """`with open_persistent_session(...)` must keep open() idempotent (single reader thread)."""
    from esp_harness.client import SessionHandle, _BaseTransport

    class DummyTransport(_BaseTransport):
        def __init__(self):
            self.opens = 0
            self.opened = False
        def open(self):
            self.opens += 1
            self.opened = True
        def close(self):
            self.opened = False
        def is_open(self):
            return self.opened
        def write_line(self, line: str):
            pass
        def read_chunk(self, timeout_s: float) -> bytes:
            import time
            time.sleep(0.02)
            return b""

    tr = DummyTransport()
    h = SessionHandle(tr)
    h.open()
    first_thread = h._reader_thread
    with h as entered:
        assert entered is h
        assert h._reader_thread is first_thread
        assert tr.opens == 1
    assert not h.is_open
