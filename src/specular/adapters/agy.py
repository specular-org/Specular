"""Adapter: agy (Google Antigravity CLI).

Options:
  --prompt=...          Task prompt (mutually exclusive with --prompt-file)
  --prompt-file=FILE    Read prompt from file (mutually exclusive with --prompt)
  --max-turns=N         Accepted for launcher compatibility; ignored
  --claude-alias=NAME   Accepted for launcher compatibility; ignored
  --effort=LEVEL        Antigravity reasoning effort (default: AGY_EFFORT)
  --model=NAME          Antigravity model slug (default: AGY_MODEL)
  --log=FILE            Log file path (required)
  --resume-state=PATH   Persist/resume the exact native Antigravity conversation
  --system-prompt-file=FILE
                        Prepend FILE to the initial prompt if not already included
  --background          Accepted; caller handles backgrounding
  --help                Show this help
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

if __package__:
    from .utils.json_cli import AdapterArgumentError, AdapterOptions, parse_options, run_json_cli
    from .utils.resume import ResumeStateError, read_session_id
    from .utils.sandbox import wrap as wrap_in_sandbox
    from .utils.switches import on as switch_on
else:
    from utils.json_cli import (  # type: ignore[import-not-found, no-redef]
        AdapterArgumentError,
        AdapterOptions,
        parse_options,
        run_json_cli,
    )
    from utils.resume import ResumeStateError, read_session_id  # type: ignore[import-not-found, no-redef]
    from utils.sandbox import wrap as wrap_in_sandbox  # type: ignore[import-not-found, no-redef]
    from utils.switches import on as switch_on  # type: ignore[import-not-found, no-redef]

HELP = __doc__
SPECULAR_ROOT = Path(__file__).resolve().parents[3]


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


def _sandbox_state_dir(env: dict[str, str]) -> Path:
    """agy's own state, which a launch writes under SPECULAR_SANDBOX=on.

    agy keeps its conversations (the ones --conversation resumes), transcripts,
    caches and logs in ~/.gemini/antigravity-cli and exits on a conversation it
    cannot save there. The rest of ~/.gemini, including agy's settings, skills,
    hooks and MCP configuration in config/, stays read-only. The directory is
    created first because srt ignores a write path that does not exist.
    """
    path = Path(env.get("HOME") or Path.home()) / ".gemini" / "antigravity-cli"
    path.mkdir(parents=True, exist_ok=True)
    return path


# The stop gate (src/specular/stop_gate.py) as an agy Stop hook. agy has no
# flag that passes hooks to one invocation, and --settings rejects "hooks", but
# it loads the plugins in .agents/plugins/ of every directory added with
# --add-dir, for that invocation only. Each launch therefore gets a temporary
# plugin holding the hook, and agy agents sharing a workspace do not share it.
STOP_GATE = Path(__file__).resolve().parents[1] / "stop_gate.py"
STOP_GATE_PLUGIN = "specular-stop-gate"


def _agy_cwd(env: dict[str, str]) -> str:
    """The working directory as agy names it: $PWD when it names the current
    directory, as Go's os.Getwd does, so a symlink in it stays unresolved."""
    pwd = env.get("PWD", "")
    if os.path.isabs(pwd):
        with contextlib.suppress(OSError):
            if os.path.samefile(pwd, "."):
                return os.path.normpath(pwd)
    return os.getcwd()


def _arm_stop_gate(env: dict[str, str]) -> Path | None:
    """Write the stop-gate plugin and return the directory to pass with --add-dir.

    agy sorts its workspaces by path and runs shell commands in the first, so
    the directory goes inside the working directory, named the way agy names
    it, where it sorts after it: in the gate's state directory when that is
    inside the working directory, else in the working directory itself.
    Returns None, and the launch runs without the gate, when the phase context
    is missing, SPECULAR_STOP_GATE is off, or the setup fails.
    """
    work_dir = env.get("SPECULAR_WORK_DIR", "")
    gate_work_dir = env.get("SPECULAR_STOP_GATE_WORK_DIR", "") or work_dir
    if not (
        work_dir
        and env.get("SPECULAR_PHASE")
        and switch_on("SPECULAR_STOP_GATE", env)
        and os.path.isdir(work_dir)
        and os.path.isdir(gate_work_dir)
    ):
        return None
    root: Path | None = None
    try:
        # Fresh fuse per agent run, through the gate's own CLI as the other adapters do.
        subprocess.run([sys.executable, str(STOP_GATE), "reset", gate_work_dir], check=False)
        state_dir = Path(gate_work_dir).resolve() / ".stop-gate"
        cwd = Path.cwd()
        parent = Path(_agy_cwd(env))
        if state_dir.is_relative_to(cwd):
            parent = parent / state_dir.relative_to(cwd)
            parent.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix=".agy-stop-gate-", dir=parent))
        plugin = root / ".agents" / "plugins" / STOP_GATE_PLUGIN
        plugin.mkdir(parents=True)
        (plugin / "plugin.json").write_text(json.dumps({"name": STOP_GATE_PLUGIN}) + "\n", encoding="utf-8")
        command = f"{shlex.quote(sys.executable)} {shlex.quote(str(STOP_GATE))} agy"
        hooks = {STOP_GATE_PLUGIN: {"Stop": [{"type": "command", "command": command, "timeout": 60}]}}
        (plugin / "hooks.json").write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
        return root
    except OSError as exc:  # fail-open: a broken gate must never wedge the run
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)
        print(f"agy adapter: stop-gate setup failed ({exc}); continuing without the gate", file=sys.stderr)
        return None


def _write_stream_json_prompt(options: AdapterOptions) -> Path:
    """Wrap the task prompt as a single NDJSON user event for agy stdin."""
    prompt_text = options.prompt_path.read_text(encoding="utf-8", errors="replace")
    if options.system_prompt_file is not None:
        system_text = options.system_prompt_file.read_text(encoding="utf-8", errors="replace").strip()
        if system_text and system_text not in prompt_text:
            prompt_text = f"{system_text}\n\n---\n\n{prompt_text}"

    payload = {"event": "user", "message": {"content": prompt_text}}
    fd, raw_path = tempfile.mkstemp(prefix="specular-agy-stdin-", suffix=".jsonl", text=True)
    stdin_path = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False))
            stream.write("\n")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            stdin_path.unlink()
        raise
    return stdin_path


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] in {"--help", "-h"}:
        print(HELP)
        return 0
    try:
        options = parse_options(
            argv,
            adapter_name="agy",
            model_env="AGY_MODEL",
            effort_env="AGY_EFFORT",
        )
    except AdapterArgumentError as exc:
        print(exc, file=sys.stderr)
        return 1

    try:
        session_id = read_session_id(
            options.resume_state,
            adapter="agy",
            cwd=os.getcwd(),
            model=options.model,
            effort=options.effort,
        )
    except ResumeStateError as exc:
        options.cleanup()
        print(f"agy adapter: {exc}", file=sys.stderr)
        return 1

    child_env = os.environ.copy()
    command = [
        "agy",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--settings",
        json.dumps({"allowNonWorkspaceAccess": True}, separators=(",", ":")),
    ]
    if session_id is not None:
        command += ["--conversation", session_id]
    if options.model:
        command += ["--model", options.model]
    if options.effort:
        command += ["--effort", options.effort]
    for directory in _extra_workspace_dirs(child_env, Path.cwd()):
        command += ["--add-dir", directory]
    gate_root = _arm_stop_gate(child_env)
    try:
        if gate_root is not None:
            command += ["--add-dir", str(gate_root)]
        if switch_on("SPECULAR_SANDBOX", child_env):
            try:
                state_dir = _sandbox_state_dir(child_env)
            except OSError as exc:
                options.cleanup()
                print(f"agy adapter: cannot prepare agy's state directory for the sandbox: {exc}", file=sys.stderr)
                return 1
            # agy runs its shell commands in a pseudo-terminal, which the macOS sandbox
            # otherwise denies ("failed to create PTY: operation not permitted").
            command = wrap_in_sandbox(
                command, child_env.get("SPECULAR_WORK_DIR") or os.getcwd(), write=[str(state_dir)], allow_pty=True
            )

        try:
            stdin_path = _write_stream_json_prompt(options)
        except OSError as exc:
            options.cleanup()
            print(f"agy adapter: failed to stage prompt: {exc}", file=sys.stderr)
            return 1

        stream_options = replace(options, prompt_path=stdin_path, temporary_prompt=True)
        try:
            return run_json_cli("agy", command, stream_options, child_env=child_env)
        finally:
            options.cleanup()
    finally:
        if gate_root is not None:
            shutil.rmtree(gate_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
