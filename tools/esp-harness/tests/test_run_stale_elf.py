"""Regression tests for `run`'s stale-ELF gate.

`run` mirrors `build`'s guard against idf.py exiting 0 without producing
a new artifact. That guard must compare the ELF's wall-clock mtime
against the build's wall-clock start (both epoch seconds), not against
`time.monotonic()` (seconds since boot).
"""
from __future__ import annotations

import os
import types
from pathlib import Path
from unittest import mock

from esp_harness.commands import run as cmd_run
from esp_harness.exit_codes import BUILD_FAILED, OK
from esp_harness.output import Output


def _args(project: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        project=project,
        port="COM_TEST",
        flash_baud=460800,
        monitor_baud=115200,
        seconds=0.0,
        until=None,
        no_build=False,
        require_match=False,
        quiet=True,
        json=True,
        verbose=False,
    )


def _project_with_elf(tmp_path: Path, age_seconds: float) -> Path:
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n", encoding="utf-8"
    )
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    elf = build_dir / "app.elf"
    elf.write_bytes(b"ELF")
    old_ts = os.path.getmtime(elf) - age_seconds
    os.utime(elf, (old_ts, old_ts))
    return elf


def _fake_idf(build_lines: list[str]):
    def fake(argv, *, project_dir, on_line):
        lines = (
            ["Wrote 1024 bytes at 0x0", "Hash of data verified."]
            if "flash" in argv
            else build_lines
        )
        for line in lines:
            on_line(line)
        return 0, lines

    return fake


def _captured():
    return types.SimpleNamespace(
        text="",
        matched_pattern=None,
        timed_out=False,
        lines=[],
    )


def _run(project: Path, build_lines: list[str]) -> int:
    out = Output(json_mode=True)
    with mock.patch.object(cmd_run, "_resolve_port", return_value=("COM_TEST", 0)), \
         mock.patch.object(cmd_run.patches, "apply_all", return_value=[]), \
         mock.patch.object(cmd_run.idf_runner, "run_idf_streaming",
                           side_effect=_fake_idf(build_lines)), \
         mock.patch.object(cmd_run.serial_io, "capture", return_value=_captured()):
        return cmd_run.run(_args(project), out)


def test_run_rejects_silent_success_with_stale_elf(tmp_path: Path):
    # ELF predates the build invocation and idf.py printed no completion
    # marker: this is the env-detection short-circuit `build` guards against.
    _project_with_elf(tmp_path, age_seconds=600.0)
    assert _run(tmp_path, ["silent no-op"]) == BUILD_FAILED


def test_run_accepts_incremental_no_op_with_stale_elf(tmp_path: Path):
    # A real incremental no-op build legitimately leaves the ELF untouched;
    # idf.py announces it via "no work to do." / "Project build complete."
    _project_with_elf(tmp_path, age_seconds=600.0)
    assert _run(tmp_path, ["ninja: no work to do.", "Project build complete."]) == OK


def test_run_accepts_fresh_elf_without_completion_marker(tmp_path: Path):
    # A freshly produced artifact needs no marker to prove it was built.
    _project_with_elf(tmp_path, age_seconds=0.0)
    assert _run(tmp_path, ["compiling..."]) == OK
