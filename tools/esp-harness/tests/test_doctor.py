"""Doctor: the most basic test — toolkit env is healthy enough to
function. Any required dep missing should turn this red on CI."""
from __future__ import annotations

import os


def test_doctor_passes(esp_harness):
    rc, payload, stderr = esp_harness("doctor", timeout=20)
    assert payload is not None, f"doctor returned no JSON (rc={rc}); stderr:\n{stderr}"

    checks = payload.get("checks") or (payload.get("details") or {}).get("checks") or []
    assert checks, f"doctor returned empty checks: {payload}"

    required = [c for c in checks if c.get("required")]
    failing = [c for c in required if c.get("status") != "ok"]

    # Pure-toolkit GitHub Actions runners (windows-latest / ubuntu-latest) test the Python
    # CLI and host sim without installing the full ESP-IDF SDK. Allow `esp-idf` alone to be
    # absent under CI while still enforcing every other required check (cmake, py:serial).
    if os.environ.get("CI") and failing and all(c.get("name") == "esp-idf" for c in failing):
        assert rc != 0
        assert payload.get("ok") is False
        return

    assert rc == 0, f"doctor exit {rc}; payload={payload}; stderr:\n{stderr}"
    assert payload["ok"] is True
    assert payload["n_missing_required"] == 0
    assert not failing, f"required failing: {failing}"
