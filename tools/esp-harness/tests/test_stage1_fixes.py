"""Unit tests for Stage 1 bug fixes (Windows paths, build stale-ELF, cycle JSON, IDF runner)."""
from __future__ import annotations

import json
import os
import time
import types
from pathlib import Path
from unittest import mock

from esp_harness.commands import build as cmd_build
from esp_harness.commands import cycle as cmd_cycle
from esp_harness.core import backtrace, idf_runner
from esp_harness.core.config import HarnessConfig
from esp_harness.exit_codes import BUILD_FAILED, OK
from esp_harness.output import Output


def test_gcc_regex_parses_windows_drive_paths():
    lines = [
        r"D:\Code\esp32-agent-dashboard\main\ui_clock.c:42:10: error: 'foo' undeclared",
        "C:/Users/dev/project/main/app.c:108: warning: unused variable 'x'",
        "/home/dev/project/main/app.c:12:5: fatal error: missing.h: No such file or directory",
    ]
    errors, warnings = cmd_build._parse_errors(lines)
    assert len(errors) == 2
    assert errors[0]["file"] == r"D:\Code\esp32-agent-dashboard\main\ui_clock.c"
    assert errors[0]["line"] == 42
    assert errors[0]["col"] == 10
    assert errors[1]["file"] == "/home/dev/project/main/app.c"
    assert len(warnings) == 1
    assert warnings[0]["file"] == "C:/Users/dev/project/main/app.c"
    assert warnings[0]["line"] == 108


def test_backtrace_regex_parses_windows_drive_paths():
    raw_lines = [
        "0x40083a91: my_func at D:/Code/project/main/app.c:42",
        r" (inlined by) inner_fn at C:\Code\project\main\util.h:15",
        "0x4008b7f1: other_fn at /home/dev/file.c:99",
    ]
    frames = backtrace._parse_addr2line(raw_lines, ["0x40083a91", "0x4008b7f1"])
    assert len(frames) == 3
    assert frames[0].file == "D:/Code/project/main/app.c"
    assert frames[0].line == 42
    assert frames[1].file == r"C:\Code\project\main\util.h"
    assert frames[1].line == 15
    assert frames[1].inlined is True
    assert frames[2].file == "/home/dev/file.c"
    assert frames[2].line == 99


def test_build_stale_elf_uses_wall_clock_and_catches_silent_refusal(tmp_path: Path):
    (tmp_path / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.16)\n", encoding="utf-8")
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    elf = build_dir / "app.elf"
    elf.write_bytes(b"ELF")
    # Make ELF look 600s old
    old_ts = time.time() - 600.0
    os.utime(elf, (old_ts, old_ts))

    args = types.SimpleNamespace(project=tmp_path, quiet=True, json=True, verbose=False)
    out = Output(json_mode=True)

    # Case 1: idf.py exited 0 without printing "Project build complete" -> must FAIL!
    with mock.patch.object(cmd_build.idf_runner, "run_idf_streaming", return_value=(0, ["silent no-op"])):
        with mock.patch.object(cmd_build.patches, "apply_all", return_value=[]):
            rc = cmd_build.run(args, out)
    assert rc == BUILD_FAILED

    # Case 2: idf.py exited 0 AND printed "Project build complete." -> incremental no-op must PASS!
    with mock.patch.object(
        cmd_build.idf_runner,
        "run_idf_streaming",
        return_value=(0, ["ninja: no work to do.", "Project build complete."]),
    ):
        with mock.patch.object(cmd_build.patches, "apply_all", return_value=[]):
            rc2 = cmd_build.run(args, out)
    assert rc2 == OK


def test_cycle_json_mode_emits_single_valid_json_and_accepts_port(tmp_path: Path, capsys):
    cfg = HarnessConfig(
        name="demo",
        version="0.1.0",
        board="esp32_s3_touch_amoled_2_16",
        port="COM9",
        modules={},
        agent_bootstrap="esp-harness manifest --json",
        agent_verify="esp-harness verify",
        agent_cycle=["build", "flash", "verify"],
        config_path=tmp_path,
        screen_size=480,
    )
    cfg.save()

    seen_calls: list[tuple[str, str | None, int]] = []

    def fake_step(name, cfg_arg, args_arg, *, sub_out, port, size, baud, quiet):
        seen_calls.append((name, port, size))
        # Simulate noisy sub-command logging to verify _SilentOutput suppresses it in --json mode
        sub_out.info("noisy build log")
        sub_out.success({"step": name}, human="HUMAN NOISE")
        return OK

    args = types.SimpleNamespace(project=tmp_path, port="COM12", size=None, baud=460800, json=True, verbose=False)
    with mock.patch.object(cmd_cycle, "_run_step", side_effect=fake_step):
        rc = cmd_cycle.run(args, Output(json_mode=True))

    assert rc == OK
    assert seen_calls == [("build", "COM12", 480), ("flash", "COM12", 480), ("verify", "COM12", 480)]
    captured = capsys.readouterr()
    # Must be a SINGLE valid JSON document on stdout — zero leaked lines!
    parsed = json.loads(captured.out)
    assert parsed["ok"] is True
    assert parsed["port"] == "COM12"
    assert parsed["size"] == 480
    assert len(parsed["steps"]) == 3


def test_idf_runner_strips_msystem_and_sets_utf8():
    fake_idf_env = {"IDF_PATH": "/fake/idf", "IDF_PYTHON_ENV_PATH": "/fake/venv", "MSYSTEM": "MINGW64"}
    with mock.patch.dict(os.environ, {"MSYSTEM": "MINGW64"}, clear=False):
        with mock.patch.object(idf_runner, "_get_idf_env", return_value=fake_idf_env):
            env = idf_runner.build_subprocess_env()
    assert "MSYSTEM" not in env
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
