"""Condition-checked performance regression ledger (domain-agnostic).

Compares a JSON measurement result against a named condition's baseline and
refuses to silently mix results measured under different operating conditions
(e.g. different input rates, mock vs hardware bus, headless vs display).

Exit semantics for CLI consumers:
  0 — every metric within threshold
  2 — usage / malformed JSON / unknown condition
  3 — condition mismatch or missing metric
  4 — at least one metric regressed
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

LEDGER_SCHEMA = "esp-harness-perf-ledger/v1"
COMPARE_SCHEMA = "esp-harness-perf-compare/v1"
_MISSING = object()


class PerfLedgerError(ValueError):
    """Malformed baseline/result or unknown condition."""


def extract_dotted(data: Any, path: str) -> Any:
    """Dotted-path lookup (`a.b.0.c`) returning `_MISSING` when absent."""
    node = data
    for part in path.split("."):
        if isinstance(node, dict):
            if part not in node:
                return _MISSING
            node = node[part]
        elif isinstance(node, list):
            if not part.lstrip("-").isdigit():
                return _MISSING
            idx = int(part)
            if not -len(node) <= idx < len(node):
                return _MISSING
            node = node[idx]
        else:
            return _MISSING
    return node


def load_json_file(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PerfLedgerError(f"Cannot read JSON file {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise PerfLedgerError(f"Expected JSON object in {p}")
    return data


def _check_condition_match(result: dict[str, Any], expected_match: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Verify result self-report fields against a baseline condition's `match` map."""
    if not expected_match:
        return "unavailable", []
    mismatches: list[dict[str, Any]] = []
    present_count = 0
    for field_path, expected in expected_match.items():
        actual = extract_dotted(result, field_path)
        if actual is _MISSING:
            continue
        present_count += 1
        if actual != expected:
            mismatches.append({"field": field_path, "expected": expected, "actual": actual})
    if present_count == 0:
        return "unavailable", []
    if mismatches:
        return "mismatch", mismatches
    return "matched", []


def auto_detect_condition(result: dict[str, Any], conditions: dict[str, dict[str, Any]]) -> str | None:
    """Return the unique condition whose `match` map matches `result`, else None."""
    matched: list[str] = []
    for cname, spec in conditions.items():
        cond_match = spec.get("match") if isinstance(spec, dict) else None
        if not isinstance(cond_match, dict) or not cond_match:
            continue
        status, _ = _check_condition_match(result, cond_match)
        if status == "matched":
            matched.append(cname)
    return matched[0] if len(matched) == 1 else None


def compare_against_baseline(
    result: dict[str, Any],
    baseline: dict[str, Any],
    *,
    condition: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Compare `result` against `baseline` under `condition`.

    Returns `(exit_code, report)` where `exit_code` is 0 (pass), 3 (mismatch/missing),
    or 4 (regression). Raises `PerfLedgerError` (exit 2) for bad baseline/condition.
    """
    conditions = baseline.get("conditions")
    if not isinstance(conditions, dict) or not conditions:
        raise PerfLedgerError("Baseline missing non-empty 'conditions' map")

    chosen = condition or auto_detect_condition(result, conditions)
    if not chosen:
        return 3, {
            "schema": COMPARE_SCHEMA,
            "ok": False,
            "status": "blocked",
            "reason": "Could not auto-detect unique condition; pass --condition explicitly",
            "available_conditions": sorted(conditions.keys()),
        }
    if chosen not in conditions:
        raise PerfLedgerError(f"Unknown condition {chosen!r}; available: {sorted(conditions.keys())}")

    spec = conditions[chosen]
    if not isinstance(spec, dict):
        raise PerfLedgerError(f"Condition {chosen!r} spec must be a JSON object")

    raw_match = spec.get("match")
    match_spec: dict[str, Any] = dict(raw_match) if isinstance(raw_match, dict) else {}
    self_check, mismatches = _check_condition_match(result, match_spec)
    if self_check == "mismatch":
        return 3, {
            "schema": COMPARE_SCHEMA,
            "ok": False,
            "status": "blocked",
            "condition": chosen,
            "self_check": self_check,
            "mismatches": mismatches,
            "reason": "Measurement condition mismatch — refusing to compare apples to oranges",
        }

    metrics = spec.get("metrics")
    if not isinstance(metrics, dict) or not metrics:
        raise PerfLedgerError(f"Condition {chosen!r} has no 'metrics' definitions")

    rows: list[dict[str, Any]] = []
    missing_metrics: list[str] = []
    regressions: list[dict[str, Any]] = []

    for mname, mspec in metrics.items():
        if not isinstance(mspec, dict):
            continue
        dotted = str(mspec.get("path", mname))
        direction = str(mspec.get("direction", "higher_is_better"))  # or "lower_is_better" / "up" / "down"
        base_val = mspec.get("baseline")
        max_pct = mspec.get("max_regression_pct")
        max_abs = mspec.get("max_regression_abs")
        floor_val = mspec.get("min_floor")
        ceil_val = mspec.get("max_ceiling")

        actual = extract_dotted(result, dotted)
        if actual is _MISSING or not isinstance(actual, (int, float)):
            missing_metrics.append(mname)
            rows.append({"metric": mname, "path": dotted, "status": "missing", "baseline": base_val, "actual": None})
            continue

        regressed = False
        delta = (actual - base_val) if isinstance(base_val, (int, float)) else None
        delta_pct = (
            round((actual - base_val) / base_val * 100.0, 2)
            if isinstance(base_val, (int, float)) and base_val != 0
            else None
        )

        higher_better = direction in ("higher_is_better", "down")
        if isinstance(base_val, (int, float)):
            if max_pct is not None and delta_pct is not None:
                if higher_better and delta_pct < -float(max_pct):
                    regressed = True
                if (not higher_better) and delta_pct > float(max_pct):
                    regressed = True
            if max_abs is not None and delta is not None:
                if higher_better and delta < -float(max_abs):
                    regressed = True
                if (not higher_better) and delta > float(max_abs):
                    regressed = True
        if floor_val is not None and actual < float(floor_val):
            regressed = True
        if ceil_val is not None and actual > float(ceil_val):
            regressed = True

        row = {
            "metric": mname,
            "path": dotted,
            "direction": direction,
            "baseline": base_val,
            "actual": actual,
            "delta": round(delta, 4) if delta is not None else None,
            "delta_pct": delta_pct,
            "status": "regressed" if regressed else "ok",
        }
        rows.append(row)
        if regressed:
            regressions.append(row)

    if missing_metrics:
        return 3, {
            "schema": COMPARE_SCHEMA,
            "ok": False,
            "status": "missing_metrics",
            "condition": chosen,
            "self_check": self_check,
            "missing_metrics": missing_metrics,
            "rows": rows,
        }
    if regressions:
        return 4, {
            "schema": COMPARE_SCHEMA,
            "ok": False,
            "status": "regressed",
            "condition": chosen,
            "self_check": self_check,
            "regressions": regressions,
            "rows": rows,
        }
    return 0, {
        "schema": COMPARE_SCHEMA,
        "ok": True,
        "status": "passed",
        "condition": chosen,
        "self_check": self_check,
        "regressions": [],
        "rows": rows,
    }
