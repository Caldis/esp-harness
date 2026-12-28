"""Capability plugin: `audio` (speaker/mic/loopback console wrapper with 30% safety cap)."""
from __future__ import annotations

import argparse
from typing import Any

from esp_harness.core.plugins import HarnessPlugin
from esp_harness.output import Output


def _register_cli(sub: Any, add_common_flags: Any) -> None:
    from esp_harness.commands import audio as cmd_audio
    cmd_audio.add_subparser(sub, add_common_flags)


def _dispatch(cmd_name: str, args: argparse.Namespace, output: Output) -> int | None:
    if cmd_name == "audio":
        from esp_harness.commands import audio as cmd_audio
        return cmd_audio.run(args, output)
    return None


PLUGIN = HarnessPlugin(
    plugin_id="audio",
    version="4.0.0",
    description="Speaker/mic/loopback console wrapper with host-enforced 30% hearing-safety volume cap.",
    capabilities=("audio",),
    manifest_commands=(
        {
            "name": "audio",
            "summary": "Speaker/mic/loopback subcommands. Volume is host-capped at 30%.",
            "args": ["tone FREQ [MS [--vol N]]", "mic [MS]", "loopback [MS]", "vol [N]", "diag [--force]"],
            "exit_codes": [0, 10, 11],
            "layer": "plugin",
            "plugin": "audio",
        },
    ),
    register_cli=_register_cli,
    dispatch=_dispatch,
)
