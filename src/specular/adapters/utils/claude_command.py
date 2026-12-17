"""The CLI the claude-code agent runs: Claude Code, or a compatible CLI named by SPECULAR_CLAUDE_COMMAND."""

from __future__ import annotations

import os

ENV = "SPECULAR_CLAUDE_COMMAND"
DEFAULT = "claude"


def claude_command() -> str:
    return os.environ.get(ENV) or DEFAULT


def runs_claude_code() -> bool:
    return claude_command() == DEFAULT
