"""Adapter: cursor-cli (Cursor CLI, ``cursor-agent``).

Options:
  --prompt=...          Task prompt (mutually exclusive with --prompt-file)
  --prompt-file=FILE    Read prompt from file (mutually exclusive with --prompt)
  --max-turns=N         Accepted for launcher compatibility; ignored
  --claude-alias=NAME   Accepted for launcher compatibility; ignored
  --effort=LEVEL        Accepted; ignored with a warning. Cursor has no effort
                        option: choose the effort in the model slug instead
                        (default: CURSOR_EFFORT)
  --model=NAME          Cursor model slug, e.g. grok-4.7-low; list them with
                        `cursor-agent models` (default: CURSOR_MODEL)
  --log=FILE            Log file path (required)
  --resume-state=PATH   Persist/resume the exact native Cursor chat
  --system-prompt-file=FILE
                        Prepend FILE to the prompt if not already included
  --background          Accepted; caller handles backgrounding
  --help                Show this help

Authenticate first with `cursor-agent login` or set CURSOR_API_KEY.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

if __package__:
    from .utils.json_cli import AdapterArgumentError, AdapterOptions, parse_options, run_json_cli
    from .utils.resume import ResumeStateError, read_session_id
else:
    from utils.json_cli import (  # type: ignore[import-not-found, no-redef]
        AdapterArgumentError,
        AdapterOptions,
        parse_options,
        run_json_cli,
    )
    from utils.resume import ResumeStateError, read_session_id  # type: ignore[import-not-found, no-redef]

HELP = __doc__
SPECULAR_ROOT = Path(__file__).resolve().parents[3]
# Oldest Cursor CLI build this adapter has been tested with. Older builds are
# still attempted; the adapter only warns.
MIN_TESTED_VERSION = "2026.11.22"
_VERSION_RE = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})\b")


def _warn_if_untested_version(executable: str) -> None:
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return  # a missing/hung CLI is reported by the real launch
    match = _VERSION_RE.match(result.stdout.strip())
    minimum = _VERSION_RE.match(MIN_TESTED_VERSION)
    if match is None or minimum is None:
        return
    if tuple(map(int, match.groups())) < tuple(map(int, minimum.groups())):
        print(
            f"cursor-cli adapter: Cursor CLI {result.stdout.strip()} is older than the oldest tested version "
            f"{MIN_TESTED_VERSION}; continuing",
            file=sys.stderr,
        )


def _chats_root(env: dict[str, str]) -> Path:
    """Where Cursor keeps chats: ``<config dir>/chats/<md5 of workspace>/<chat id>/``."""
    configured = env.get("CURSOR_CONFIG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser() / "chats"
    xdg = env.get("XDG_CONFIG_HOME", "").strip()
    if xdg and (Path(xdg) / "cursor" / "chats").is_dir():
        return Path(xdg) / "cursor" / "chats"
    return Path(env.get("HOME") or Path.home()) / ".cursor" / "chats"


# Cursor writes meta.json when it creates a chat and keeps the messages in store.db.
_CHAT_FILES = ("meta.json", "store.db")


def _chat_exists(env: dict[str, str], session_id: str) -> bool | None:
    """Whether Cursor still stores chat ``session_id``; None when that cannot be told.

    Cursor does not reject ``--resume`` of an unknown ID: it silently starts a
    new chat under that ID. Resuming must therefore verify the chat first, or a
    lost or cleaned-up chat would continue with no history while looking resumed.
    """
    root = _chats_root(env)
    if not root.is_dir():
        return None  # unknown storage layout: do not block resume on a guess
    try:
        return any((workspace / session_id / name).is_file() for workspace in root.iterdir() for name in _CHAT_FILES)
    except OSError:
        return None


def _extra_workspace_dirs(env: dict[str, str], cwd: Path) -> list[str]:
    """Return existing Specular/target directories outside cwd for --add-dir."""
    candidates = [
        env.get("SPECULAR_ROOT") or str(SPECULAR_ROOT),
        env.get("SPECULAR_TARGET_REPO_DIR", ""),
        env.get("SPECULAR_WORK_DIR", ""),
    ]
    resolved_cwd = cwd.resolve()
    dirs: list[str] = []
    seen: set[Path] = {resolved_cwd}
    for candidate in candidates:
        if not candidate:
            continue
        try:
            path = Path(candidate).expanduser().resolve()
        except OSError:
            continue
        if path.is_dir() and path not in seen:
            dirs.append(str(path))
            seen.add(path)
    return dirs


def _stage_prompt(options: AdapterOptions) -> AdapterOptions:
    """Prepend the pinned rules to the stdin prompt unless the prompt already holds them.

    Cursor has no system-prompt option, and it reads rule files (AGENTS.md,
    .cursor/rules) only from the workspace, which Specular must not modify.
    """
    if options.system_prompt_file is None:
        return options
    system_text = options.system_prompt_file.read_text(encoding="utf-8", errors="replace").strip()
    prompt_text = options.prompt_path.read_text(encoding="utf-8", errors="replace")
    if not system_text or system_text in prompt_text:
        return options
    fd, raw_path = tempfile.mkstemp(prefix="specular-cursor-cli-stdin-", suffix=".txt", text=True)
    staged = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(f"{system_text}\n\n---\n\n{prompt_text}")
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return replace(options, prompt_path=staged, temporary_prompt=True)


# The TLC task tools and context tools exist only for one run. Cursor loads a
# plugin directory for a single invocation with --plugin-dir, and the MCP
# servers in the plugin's mcp.json need no approval and are not written to any
# Cursor configuration. Each invocation, including a resume, therefore gets a
# temporary plugin holding the run's servers, and concurrent runs do not
# interact. Cursor names the servers plugin-<directory name>-<server>, so the
# directory name is fixed: a resumed chat then finds the tools under the names
# it used before. The plugin is created next to the run's own TLC tool
# configuration, which holds the same entry: Specular stops an interrupted
# agent with SIGKILL after a short grace period, before the adapter can remove
# the plugin, and a plugin left behind then stays inside the run directory.
PLUGIN_NAME = "specular"
TLC_WAIT_LIMIT_SECONDS = 45
# server name -> Specular's per-run MCP JSON variable
_MCP_SOURCES = {"specular_tlc": "SPECULAR_TLC_TOOL_JSON", "specular_context": "SPECULAR_CONTEXT_MCP_JSON"}
# Context-control phases (specular.context_control.CONTEXT_CONTROL_PHASES) get the context tools.
_CONTEXT_PHASES = {"incremental", "main"}


def _run_servers(env: dict[str, str]) -> dict[str, dict[str, object]]:
    """The Specular MCP server entries this run gets, from Specular's per-run JSON."""
    servers: dict[str, dict[str, object]] = {}
    for server, source in _MCP_SOURCES.items():
        if server == "specular_context" and env.get("SPECULAR_PHASE") not in _CONTEXT_PHASES:
            continue
        try:
            entry = dict(json.loads(env.get(source) or "null")["mcpServers"][server])
        except (ValueError, KeyError, TypeError):
            continue
        if server == "specular_tlc":
            # Cursor ends every MCP tool call after a fixed 60 s; keep each wait_tlc below it.
            server_env = entry.get("env")
            entry["env"] = {
                **(server_env if isinstance(server_env, dict) else {}),
                "SPECULAR_TLC_TOOL_WAIT_LIMIT": str(TLC_WAIT_LIMIT_SECONDS),
            }
        servers[server] = entry
    return servers


def _plugin_location(env: dict[str, str]) -> str | None:
    """The run's TLC tool directory when it exists, else the system temporary directory."""
    config = env.get("SPECULAR_TLC_TOOL_CONFIG", "")
    if config and Path(config).parent.is_dir():
        return str(Path(config).parent)
    return None


def _write_plugin(parent: Path, servers: dict[str, dict[str, object]]) -> Path:
    """Write a Cursor plugin that provides ``servers`` under ``parent``; return its directory."""
    plugin = parent / PLUGIN_NAME
    (plugin / ".cursor-plugin").mkdir(parents=True)
    (plugin / ".cursor-plugin" / "plugin.json").write_text(json.dumps({"name": PLUGIN_NAME}), encoding="utf-8")
    # The context server's entry carries the run's request token.
    fd = os.open(plugin / "mcp.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"mcpServers": servers}, stream, indent=2)
    return plugin


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] in {"--help", "-h"}:
        print(HELP)
        return 0
    try:
        options = parse_options(
            argv,
            adapter_name="cursor-cli",
            model_env="CURSOR_MODEL",
            effort_env="CURSOR_EFFORT",
        )
    except AdapterArgumentError as exc:
        print(exc, file=sys.stderr)
        return 1

    child_env = os.environ.copy()
    try:
        session_id = read_session_id(
            options.resume_state,
            adapter="cursor-cli",
            cwd=os.getcwd(),
            model=options.model,
            effort=options.effort,
        )
    except ResumeStateError as exc:
        options.cleanup()
        print(f"cursor-cli adapter: {exc}", file=sys.stderr)
        return 1
    if session_id is not None and _chat_exists(child_env, session_id) is False:
        options.cleanup()
        print(
            f"cursor-cli adapter: resume state names Cursor chat {session_id}, but Cursor no longer stores it "
            f"under {_chats_root(child_env)}; refusing to start an empty chat under that ID",
            file=sys.stderr,
        )
        return 1

    if options.effort:
        print(
            f"cursor-cli adapter: Cursor CLI has no effort option, so effort={options.effort!r} is ignored. "
            "Cursor selects the effort with the model name: pass a name that includes it as the model "
            "(--model, CURSOR_MODEL, or the model of a profile), for example grok-4.7-low; "
            "`cursor-agent models` lists the available names",
            file=sys.stderr,
        )
    executable = "cursor-agent"
    _warn_if_untested_version(executable)

    # -p: headless. --trust: skip the workspace-trust prompt. --force: without it
    # Cursor silently rejects shell commands (the run still exits 0).
    # --stream-partial-output: in whole-message mode Cursor joins the text the
    # agent writes after a background command finishes onto its previous
    # message without a separator, hiding the boundary (and a final VERDICT line).
    command = [
        executable,
        "-p",
        "--output-format",
        "stream-json",
        "--stream-partial-output",
        "--trust",
        "--force",
    ]
    if session_id is not None:
        # The exact chat ID captured from this logical turn; never --continue.
        command += ["--resume", session_id]
    if options.model:
        command += ["--model", options.model]
    for directory in _extra_workspace_dirs(child_env, Path.cwd()):
        command += ["--add-dir", directory]

    try:
        stream_options = _stage_prompt(options)
    except OSError as exc:
        options.cleanup()
        print(f"cursor-cli adapter: failed to stage prompt: {exc}", file=sys.stderr)
        return 1
    servers = _run_servers(child_env)
    plugin_parent: Path | None = None
    try:
        if servers:
            plugin_parent = Path(tempfile.mkdtemp(prefix="cursor-plugin-", dir=_plugin_location(child_env)))
            command += ["--plugin-dir", str(_write_plugin(plugin_parent, servers))]
        return run_json_cli("cursor-cli", command, stream_options, child_env=child_env)
    finally:
        options.cleanup()
        stream_options.cleanup()
        if plugin_parent is not None:
            shutil.rmtree(plugin_parent, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
