"""Unit & C-compilation tests for Stage 2 reusable foundation modules."""
from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest

from esp_harness.core.board_lock import BoardBusy, board_lock, lock_status
from esp_harness.core.hardware_registry import BoardBinding, lookup_local_port, save_binding
from esp_harness.core.hygiene import check_agent_docs, check_cross_platform, clean_harness_dir
from esp_harness.core.measurement_guard import MeasurementGuard, MeasurementInterrupted, load_guard, save_guard
from esp_harness.core.ota_push import (
    APP_DESC_ELF_SHA256_OFFSET,
    APP_DESC_MAGIC,
    APP_DESC_OFFSET,
    APP_IMAGE_MAGIC,
    OtaError,
    inspect_app_image,
)
from esp_harness.core.ports import resolve_port
from esp_harness.core.sdkconfig_guard import ensure_sdkconfig_matches, fingerprint_of, write_build_provenance

MONOREPO_ROOT = Path(__file__).resolve().parents[3]


def test_hardware_registry_and_resolve_port_priority(tmp_path: Path):
    save_binding(
        tmp_path,
        BoardBinding(name="bench", port="COM19", board="esp32_s3_touch_amoled_2_16", flash_size_mb=16),
    )
    assert lookup_local_port(project_dir=tmp_path) == "COM19"
    assert lookup_local_port(board="esp32_s3_touch_amoled_2_16", project_dir=tmp_path) == "COM19"

    # CLI override wins over hardware.local.json
    p, code = resolve_port("COM7", config_port="COM9", project_dir=tmp_path)
    assert (p, code) == ("COM7", 0)

    # hardware.local.json wins over harness.json config_port
    p2, code2 = resolve_port(None, config_port="COM9", board="esp32_s3_touch_amoled_2_16", project_dir=tmp_path)
    assert (p2, code2) == ("COM19", 0)


def test_board_lock_reentrancy_and_cross_thread_exclusion(tmp_path: Path):
    with board_lock("testboard", purpose="outer", root=tmp_path):
        # Same thread reentrancy succeeds
        with board_lock("testboard", purpose="inner", root=tmp_path):
            pass

        # Different thread with timeout=0 must raise BoardBusy
        other_exc: list[Exception] = []

        def worker() -> None:
            try:
                with board_lock("testboard", purpose="rival", root=tmp_path, timeout=0.0):
                    pass
            except Exception as e:
                other_exc.append(e)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=2.0)
        assert len(other_exc) == 1 and isinstance(other_exc[0], BoardBusy)

    status = lock_status("testboard", root=tmp_path)
    assert status["locked"] is False


def test_sdkconfig_guard_and_provenance(tmp_path: Path):
    defaults = tmp_path / "sdkconfig.defaults"
    sdkconfig = tmp_path / "sdkconfig"
    defaults.write_text("CONFIG_FOO=y\n", encoding="utf-8")
    sdkconfig.write_text("CONFIG_FOO=y\nCONFIG_STALE=y\n", encoding="utf-8")

    # First run with existing sdkconfig and no stamp -> drops sdkconfig and writes stamp
    assert ensure_sdkconfig_matches(sdkconfig, defaults) is True
    assert not sdkconfig.exists()

    # Recreate sdkconfig; unchanged defaults -> does not drop
    sdkconfig.write_text("CONFIG_FOO=y\n", encoding="utf-8")
    assert ensure_sdkconfig_matches(sdkconfig, defaults) is False
    assert sdkconfig.exists()

    # Edit defaults -> drops sdkconfig
    fp1 = fingerprint_of(defaults)
    defaults.write_text("CONFIG_FOO=y\nCONFIG_BAR=y\n", encoding="utf-8")
    assert fingerprint_of(defaults) != fp1
    assert ensure_sdkconfig_matches(sdkconfig, defaults) is True
    assert not sdkconfig.exists()

    elf = tmp_path / "app.elf"
    elf.write_bytes(b"\x7fELFdemo")
    prov = write_build_provenance(tmp_path, elf_path=elf, target="esp32s3")
    assert prov.is_file()


def test_measurement_guard_detects_reboot_and_elf_change(tmp_path: Path):
    g = MeasurementGuard(require_elf_sha=True)
    g.observe({"firmware_elf_sha256": "a" * 64, "uptime_us": 1_000_000}, label="step1")
    g.observe({"firmware_elf_sha256": "a" * 64, "uptime_us": 2_000_000}, label="step2")

    state_file = tmp_path / "guard.json"
    save_guard(g, state_file)
    g2 = load_guard(state_file)
    assert g2.summary()["ok"] is True

    # Reboot detected via non-increasing uptime
    with pytest.raises(MeasurementInterrupted, match="restarted"):
        g2.observe({"firmware_elf_sha256": "a" * 64, "uptime_us": 500_000}, label="step3")

    # Reflash detected via changed ELF SHA
    g3 = MeasurementGuard(require_elf_sha=True)
    g3.observe({"firmware_elf_sha256": "a" * 64, "uptime_ms": 1000}, label="s1")
    with pytest.raises(MeasurementInterrupted, match="firmware changed"):
        g3.observe({"firmware_elf_sha256": "b" * 64, "uptime_ms": 2000}, label="s2")


def test_ota_inspect_app_image(tmp_path: Path):
    img = bytearray(512)
    img[0] = APP_IMAGE_MAGIC
    struct.pack_into("<I", img, APP_DESC_OFFSET, APP_DESC_MAGIC)
    fake_elf_sha = bytes(range(32))
    off = APP_DESC_OFFSET + APP_DESC_ELF_SHA256_OFFSET
    img[off : off + 32] = fake_elf_sha
    p = tmp_path / "app.bin"
    p.write_bytes(bytes(img))

    meta = inspect_app_image(p)
    assert meta.size == 512
    assert meta.elf_sha256 == fake_elf_sha.hex()
    assert meta.sha256 == hashlib.sha256(bytes(img)).hexdigest()

    bad = tmp_path / "bad.bin"
    bad.write_bytes(b"NOT_AN_ESP_IMAGE" * 40)
    with pytest.raises(OtaError):
        inspect_app_image(bad)


def test_hygiene_checks_and_harness_quota(tmp_path: Path):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "bad.py").write_text('PORT = "COM9"\nPATH = "D:\\\\Code"\nimport msvcrt\n', encoding="utf-8")
    findings = check_cross_platform(tmp_path)
    cats = {f.category for f in findings}
    assert {"hardcoded-port", "hardcoded-path", "cross-platform"} <= cats

    (tmp_path / "AGENTS.md").write_text("See `tools/missing.py`.\n", encoding="utf-8")
    doc_findings = check_agent_docs(tmp_path)
    assert any(f.category == "dead-doc-ref" for f in doc_findings)

    # Quota prunes oldest non-preserved files while keeping golden/
    hdir = tmp_path / ".harness"
    (hdir / "golden").mkdir(parents=True)
    golden_file = hdir / "golden" / "ref.png"
    golden_file.write_bytes(b"G" * 1024)
    old_cap = hdir / "old.png"
    new_cap = hdir / "new.png"
    old_cap.write_bytes(b"O" * 2048)
    new_cap.write_bytes(b"N" * 2048)
    import os
    os.utime(old_cap, (time.time() - 300, time.time() - 300))

    res = clean_harness_dir(tmp_path, max_mb=0.003, apply=True)
    assert res["pruned_count"] >= 1
    assert not old_cap.exists()
    assert golden_file.exists()


def test_tiny_json_c_host_compile_and_run(tmp_path: Path):
    cc = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("No host C compiler on PATH")
    util_dir = MONOREPO_ROOT / "components" / "esp-harness-util"
    driver = tmp_path / "test_tj.c"
    driver.write_text(
        r'''
#include <stdio.h>
#include <string.h>
#include "harness/tiny_json.h"
int main(void) {
    const char *j = "{\"name\":\"claude\",\"pct\":73.5,\"nested\":{\"ok\":true}}";
    char name[32] = {0};
    double pct = 0.0;
    if (!tj_object_get_string(j, j + strlen(j), "name", name, sizeof(name))) return 1;
    if (strcmp(name, "claude") != 0) return 2;
    if (!tj_object_get_double(j, j + strlen(j), "pct", &pct)) return 3;
    if (pct < 73.4 || pct > 73.6) return 4;
    puts("TINY_JSON_OK");
    return 0;
}
''',
        encoding="utf-8",
    )
    exe = tmp_path / ("test_tj.exe" if Path(cc).suffix.lower() == ".exe" else "test_tj")
    p = subprocess.run(
        [cc, "-std=c11", "-Wall", "-Wextra", f"-I{util_dir / 'include'}",
         str(driver), str(util_dir / "src" / "tiny_json.c"), "-o", str(exe)],
        capture_output=True,
        text=True,
    )
    assert p.returncode == 0, p.stderr
    run = subprocess.run([str(exe)], capture_output=True, text=True)
    assert run.returncode == 0 and "TINY_JSON_OK" in run.stdout
