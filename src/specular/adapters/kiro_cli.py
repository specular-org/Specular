"""Adapter: kiro-cli (Kiro CLI).

Options:
  --prompt=...          Task prompt (mutually exclusive with --prompt-file)
  --prompt-file=FILE    Read prompt from file (mutually exclusive with --prompt)
  --max-turns=N         Accepted for launcher compatibility; ignored
  --claude-alias=NAME   Accepted for launcher compatibility; ignored
  --effort=LEVEL        Kiro reasoning effort, e.g. low, medium, high; the levels
                        depend on the model (default: KIRO_EFFORT)
  --model=NAME          Kiro model ID; list them with `kiro-cli chat --list-models`
                        (default: KIRO_MODEL)
  --log=FILE            Log file path (required)
  --resume-state=PATH   Persist/resume the exact native Kiro session
  --system-prompt-file=FILE
                        Prepend FILE to the prompt if not already included
  --background          Accepted; caller handles backgrounding
  --help                Show this help

Authenticate first with `kiro-cli login` or set KIRO_API_KEY.
"""

from __future__ import annotations

import os
import re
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
# Oldest Kiro CLI build this adapter has been tested with. Older builds are
# still attempted; the adapter only warns.
MIN_TESTED_VERSION = "3.7.1"
_VERSION_RE = re.compile(r"^\s*kiro-cli\s+(\d+)\.(\d+)\.(\d+)\b")


def _warn_if_untested_version(executable: str) -> None:
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return  # a missing/hung CLI is reported by the real launch
    match = _VERSION_RE.search(result.stdout)
    minimum = _VERSION_RE.match(f"kiro-cli {MIN_TESTED_VERSION}")
    if match is None or minimum is None:
        return
    if tuple(map(int, match.groups())) < tuple(map(int, minimum.groups())):
        print(
            f"kiro-cli adapter: Kiro CLI {match.group(0)} is older than the oldest tested version "
            f"{MIN_TESTED_VERSION}; continuing",
            file=sys.stderr,
        )


def _stage_prompt(options: AdapterOptions) -> AdapterOptions:
    """Prepend the pinned rules to the stdin prompt unless the prompt already holds them.

    Kiro takes its system prompt from an agent configuration, which Specular
    must not write into the analyzed workspace or the user's Kiro settings.
    """
    if options.system_prompt_file is None:
        return options
    system_text = options.system_prompt_file.read_text(encoding="utf-8", errors="replace").strip()
    prompt_text = options.prompt_path.read_text(encoding="utf-8", errors="replace")
    if not system_text or system_text in prompt_text:
        return options
    fd, raw_path = tempfile.mkstemp(prefix="specular-kiro-cli-stdin-", suffix=".txt", text=True)
    staged = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(f"{system_text}\n\n---\n\n{prompt_text}")
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return replace(options, prompt_path=staged, temporary_prompt=True)


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] in {"--help", "-h"}:
        print(HELP)
        return 0
    try:
        options = parse_options(
            argv,
            adapter_name="kiro-cli",
            model_env="KIRO_MODEL",
            effort_env="KIRO_EFFORT",
        )
    except AdapterArgumentError as exc:
        print(exc, file=sys.stderr)
        return 1

    try:
        session_id = read_session_id(
            options.resume_state,
            adapter="kiro-cli",
            cwd=os.getcwd(),
            model=options.model,
            effort=options.effort,
        )
    except ResumeStateError as exc:
        options.cleanup()
        print(f"kiro-cli adapter: {exc}", file=sys.stderr)
        return 1

    executable = "kiro-cli"
    _warn_if_untested_version(executable)

    # --v3: the engine whose stream-json carries runError details; headless runs
    #   otherwise pick an engine from the other flags. stream-json implies --no-interactive.
    # --trust-all-tools: there is nobody to approve a tool call.
    # No --trust-workspace: it only skips an interactive prompt, which a headless run never shows.
    command = [
        executable,
        "chat",
        "--v3",
        "--no-interactive",
        "--trust-all-tools",
        "--output-format",
        "stream-json",
    ]
    if session_id is not None:
        # The exact session ID captured from this logical turn; never --resume,
        # which takes the newest session of the directory. Kiro refuses an
        # unknown ID with a runError, so a lost session is not silently replaced.
        command += ["--resume-id", session_id]
    if options.model:
        command += ["--model", options.model]
    if options.effort:
        command += ["--effort", options.effort]

    try:
        stream_options = _stage_prompt(options)
    except OSError as exc:
        options.cleanup()
        print(f"kiro-cli adapter: failed to stage prompt: {exc}", file=sys.stderr)
        return 1
    try:
        return run_json_cli("kiro-cli", command, stream_options, child_env=os.environ.copy())
    finally:
        options.cleanup()
        stream_options.cleanup()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
