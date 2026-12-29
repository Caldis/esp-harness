"""Pytest plugin (`pytest11`) providing zero-boilerplate hardware-in-the-loop fixtures.

Registered automatically when `esp-harness` is installed. Any consumer project
(headless USB-HID mouse tester, vehicle telemetry bench, or display dashboard)
can request `harness_config`, `harness_port`, `harness_session`,
`harness_persistent_session`, or `harness_ledger` directly in pytest functions
without writing serial/port boilerplate.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

import pytest

from esp_harness.client import SessionHandle, open_persistent_session
from esp_harness.core.config import HarnessConfig, load_config
from esp_harness.core.console_session import ConsoleSession
from esp_harness.core.perf_ledger import compare_against_baseline, load_json_file
from esp_harness.core.ports import resolve_port


def pytest_addoption(parser: Any) -> None:
    group = parser.getgroup("esp-harness")
    group.addoption("--harness-port", action="store", default=None, help="Explicit ESP32 serial port")
    group.addoption("--harness-project", action="store", default=None, help="Project directory containing harness.json")
    group.addoption("--harness-baud", action="store", type=int, default=115200, help="Console baud rate")


@pytest.fixture(scope="session")
def harness_config(request: Any) -> HarnessConfig | None:
    proj = request.config.getoption("--harness-project")
    return load_config(Path(proj).resolve() if proj else None)


@pytest.fixture(scope="session")
def harness_port(request: Any, harness_config: HarnessConfig | None) -> str:
    explicit = request.config.getoption("--harness-port")
    port, _ = resolve_port(
        explicit,
        config_port=harness_config.port if harness_config and harness_config.port else None,
        board=harness_config.board if harness_config and harness_config.board else None,
        endpoint="console",
        project_dir=harness_config.config_path if harness_config else None,
        emit_failure=False,
    )
    if not port:
        pytest.skip("No ESP32 device connected; pass --harness-port to run hardware tests")
    return port


@pytest.fixture(scope="function")
def harness_session(request: Any, harness_port: str) -> Iterator[ConsoleSession]:
    baud = int(request.config.getoption("--harness-baud"))
    with ConsoleSession(harness_port, baud=baud) as session:
        yield session


@pytest.fixture(scope="function")
def harness_persistent_session(request: Any, harness_port: str) -> Iterator[SessionHandle]:
    """Persistent bidirectional session supporting concurrent writes and async `EVT:` streams."""
    baud = int(request.config.getoption("--harness-baud"))
    with open_persistent_session(harness_port, baud=baud) as session:
        yield session


@pytest.fixture(scope="session")
def harness_ledger() -> Any:
    """Expose condition-checked baseline comparator directly inside pytest suites."""
    def _compare(result: dict[str, Any], baseline_path: str | Path, *, condition: str | None = None) -> dict[str, Any]:
        baseline = load_json_file(baseline_path)
        rc, report = compare_against_baseline(result, baseline, condition=condition)
        assert rc == 0, f"Perf ledger check failed (rc={rc}): {report}"
        return report

    return _compare
