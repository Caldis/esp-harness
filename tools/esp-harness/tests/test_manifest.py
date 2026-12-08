"""Manifest parity: toolkit_commands must match cli.build_parser() 1:1."""
from __future__ import annotations

from esp_harness import cli
from esp_harness.commands.manifest import TOOLKIT_COMMANDS


def _cli_subcommands() -> set[str]:
    parser = cli.build_parser()
    for action in parser._actions:
        if hasattr(action, "choices") and action.choices:
            return set(action.choices.keys())
    return set()


def test_manifest_matches_cli_subcommands_exactly():
    cli_cmds = _cli_subcommands()
    man_cmds = {str(c["name"]) for c in TOOLKIT_COMMANDS}
    assert cli_cmds == man_cmds, (
        f"CLI vs manifest drift: missing_in_manifest={sorted(cli_cmds - man_cmds)}, "
        f"missing_in_cli={sorted(man_cmds - cli_cmds)}"
    )


def test_manifest_returns_toolkit_inventory(esp_harness):
    rc, payload, stderr = esp_harness("manifest", "--no-device", timeout=20)
    assert rc == 0, f"manifest exit {rc}; stderr:\n{stderr}"
    assert payload is not None
    toolkit_cmds = payload.get("toolkit_commands") or []
    assert {c["name"] for c in toolkit_cmds} == _cli_subcommands()
    for c in toolkit_cmds:
        assert "name" in c and "summary" in c, f"malformed manifest entry: {c}"
