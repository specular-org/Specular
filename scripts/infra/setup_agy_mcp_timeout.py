#!/usr/bin/env python3
"""Set the tool-call timeout of a Specular MCP server in Antigravity CLI.

`agy mcp add` writes a server entry into ~/.gemini/config/mcp_config.json but
has no option for its `timeoutSeconds`. Run after it, this helper sets that
field on the entry and changes nothing else in the file:

  * the entry must match the server Specular registered (command, args and
    SPECULAR_ROOT); otherwise it is left alone;
  * an entry that already has its own non-zero timeoutSeconds keeps it;
  * a missing, unreadable or invalid file, or a symbolic link, is never written;
  * otherwise the field is set and the file replaced atomically.

Usage: setup_agy_mcp_timeout.py CONFIG_FILE NAME PROJECT_ROOT PYTHON SERVER SECONDS
Exit status: 0 set or already configured, 3 cannot configure, 2 usage.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

UNCHANGED = 3


def set_timeout(config: Path, name: str, project_root: str, python: str, server: str, seconds: int) -> tuple[int, str]:
    if config.is_symlink():
        return UNCHANGED, f"{config} is a symbolic link and was left unchanged"
    if not config.exists():
        return UNCHANGED, f"{config} was not found"
    try:
        payload = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return UNCHANGED, f"{config} could not be read as JSON ({exc}); it was left unchanged"
    servers = payload.get("mcpServers") if isinstance(payload, dict) else None
    entry = servers.get(name) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return UNCHANGED, f"agy MCP '{name}' was not found in {config}"
    env = entry.get("env")
    if (
        entry.get("command") != python
        or entry.get("args") != [server]
        or not isinstance(env, dict)
        or env.get("SPECULAR_ROOT") != project_root
    ):
        return UNCHANGED, f"agy MCP '{name}' in {config} differs from Specular's and was left unchanged"
    current = entry.get("timeoutSeconds", 0)
    # type() rather than isinstance(): JSON true/false must not pass as 1/0.
    if type(current) is int and current == seconds:
        return 0, f"agy MCP timeout already set: {name} ({seconds} s)"
    if type(current) is not int:
        return UNCHANGED, f"agy MCP '{name}' keeps its own timeoutSeconds ({json.dumps(current)})"
    if current != 0:
        return 0, f"agy MCP '{name}' keeps its own timeoutSeconds ({current})"
    entry["timeoutSeconds"] = seconds
    fd, raw = tempfile.mkstemp(prefix=f".{config.name}.", dir=config.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
        os.chmod(raw, config.stat().st_mode & 0o777)
        os.replace(raw, config)
    except BaseException:
        Path(raw).unlink(missing_ok=True)
        raise
    return 0, f"agy MCP timeout set: {name} ({seconds} s)"


def main(argv: list[str]) -> int:
    if len(argv) != 6 or not argv[5].isdecimal() or int(argv[5]) <= 0:
        print(__doc__, file=sys.stderr)
        return 2
    config, name, project_root, python, server, raw_seconds = argv
    seconds = int(raw_seconds)
    status, message = set_timeout(Path(config), name, project_root, python, server, seconds)
    print(message)
    if status == UNCHANGED:
        print(f'  To use Specular\'s limit, set "timeoutSeconds": {seconds} in the "{name}" entry in {config}')
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
