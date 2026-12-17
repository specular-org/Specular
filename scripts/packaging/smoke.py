"""Run with the new environment's Python, outside the checkout. No provider calls."""

import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

import specular_cli

APP = Path(sysconfig.get_path("scripts")) / "specular"
BUNDLE = Path(specular_cli.__file__).parent / "_runtime"
COMMANDS = [
    "setup",
    "run",
    "ci",
    "ci-result",
    "findings",
    "batch",
    "analyze",
    "specgen",
    "harness",
    "validate",
    "confirm",
    "classify",
    "review",
]
AGENTS = ["claude-code", "codex", "copilot-cli", "cursor-cli", "kiro-cli", "opencode", "pi", "agy"]


def run(*args, stdin="", timeout=60, **extra):
    process = subprocess.run(
        args, input=stdin, capture_output=True, text=True, timeout=timeout, env={**os.environ, **extra}
    )
    if process.returncode:
        raise SystemExit(f"{args} failed ({process.returncode})\n{process.stdout[-2500:]}\n{process.stderr[-2500:]}")
    return process.stdout


def tool_checks(runtime):
    env = {"SPECULAR_ROOT": str(runtime), "SPECULAR_PYTHON": sys.executable}
    for tool in ("trace_debugger", "spec_analyzer", "inv_checking_tool", "context_control"):
        directory = runtime / "tools" / tool
        run(
            directory / ".venv/bin/python",
            "-I",
            Path(__file__).with_name("mcp_probe.py"),
            directory / "mcp_server.py",
            **env,
        )
        print(f"{tool}: listed tools", flush=True)

    Path("Tiny.tla").write_text("---- MODULE Tiny ----\nVARIABLE x\nInit == x = FALSE\nNext == x' = ~x\n====\n")
    Path("Tiny.cfg").write_text("INIT Init\nNEXT Next\n")
    tla = runtime / "lib/tla2tools.jar"
    cfa = runtime / "tools/cfa/target/tlaplus-parser-1.0-SNAPSHOT-jar-with-dependencies.jar"
    run("java", "-cp", tla, "tla2sany.SANY", "Tiny.tla")
    run("java", "-cp", os.pathsep.join(map(str, [cfa, tla])), "CFG.SANYTransformerCli", "Tiny.tla", "Result.tla")
    assert Path("Result.tla").stat().st_size
    run(
        "bash",
        runtime / "scripts/infra/run_model_check.sh",
        "-s",
        "Tiny.tla",
        "-c",
        "Tiny.cfg",
        "-w",
        "1",
        "-m",
        "512M",
        "-M",
        "256M",
        "-t",
        "1",
        "-o",
        "tlc.log",
        timeout=30,
        **env,
    )
    assert "2 distinct states" in Path("tlc.log").read_text()
    run(
        runtime / "tools/tlc_tools/.venv/bin/python",
        "-I",
        Path(__file__).with_name("mcp_probe.py"),
        "--tlc",
        timeout=60,
        **env,
    )
    print("TLC through MCP passed with a broken python3 on PATH.", flush=True)


def check_upgrade(runtime, project):
    """Changing only the CLI version must not replace tools or agent config."""
    metadata = runtime / "setup.json"
    state = json.loads(metadata.read_text())
    state["setup_cli_version"] = "0.0.1"
    metadata.write_text(json.dumps(state))
    before = metadata.stat().st_mtime_ns
    outputs = [
        *runtime.glob("tools/*/.venv/pyvenv.cfg"),
        *runtime.glob("lib/*.jar"),
        *runtime.glob("tools/cfa/target/*-with-dependencies.jar"),
        Path.home() / ".codex/config.toml",
    ]
    assert len(outputs) == 9
    stamps = [(item.stat().st_ino, item.stat().st_mtime_ns) for item in outputs]
    run(APP, "setup", "--check", timeout=180)
    assert before == metadata.stat().st_mtime_ns
    run(APP, "setup", "--tools-only", timeout=180)
    assert stamps == [(item.stat().st_ino, item.stat().st_mtime_ns) for item in outputs]
    assert (project / ".agents/skills/code-analysis/SKILL.md").is_file()


def analysis_check(home, project, runtime):
    # Run the packaged launcher, prompt renderer, adapter and output handling.
    # Only the external provider CLI is a fixture.
    binary = home / "bin"
    claude = binary / "claude"
    claude.write_text(
        """#!/bin/sh
set -eu
test "$SPECULAR_ROOT" = "$EXPECTED_RUNTIME"
test -f "$SPECULAR_ROOT/skills/code_analysis/SKILL.md"
test -f "$SPECULAR_TLC_TOOL_CONFIG"
cat >/dev/null
echo 'Fixture brief' > "$SPECULAR_WORK_DIR/modeling-brief.md"
echo '{"type":"result","subtype":"success","session_id":"fixture","result":"done","usage":{"input_tokens":3,"output_tokens":1},"total_cost_usd":0}'
"""
    )
    claude.chmod(0o755)
    output = home / "explicit run"
    output.mkdir()
    run(
        APP,
        "analyze",
        "--agent=claude-code",
        "--max-turns=1",
        "--policy-retries=0",
        "--transient-resumes=0",
        f"--artifact={project}",
        "sample",
        SPECULAR_RUN_DIR=str(output),
        EXPECTED_RUNTIME=str(runtime),
    )
    assert (output / "sample/.specular-output/modeling-brief.md").read_text().strip() == "Fixture brief"


def smoke(home):
    project = home / "empty project"
    project.mkdir()
    os.chdir(project)
    for name in list(os.environ):
        if name.startswith(("SPECULAR_", "SPECULA_", "CODEX_", "CLAUDE_", "GITHUB_")):
            del os.environ[name]
    os.environ.update(HOME=str(home), PYTHONPATH=str(project), PIP_DISABLE_PIP_VERSION_CHECK="1")
    (project / "specular.py").write_text("raise RuntimeError('imported a local module')\n")
    assert BUNDLE.is_dir()
    if sys.version_info < (3, 11):
        # uv tool environments do not include pip or its vendored TOML reader.
        import tomli

        assert tomli.loads("[skills]") == {"skills": {}}
    assert run(APP, "--version").strip() == "specular " + importlib.metadata.version("specular-cli")
    help_text = run(APP, "--help")
    for command in COMMANDS:
        assert command in help_text
        assert "specular " + command in run(APP, command, "--help")
    state = home / ".specular"
    assert not state.exists()
    for agent in AGENTS:
        run("bash", BUNDLE / f"scripts/launch/adapters/{agent}.sh", "--help", SPECULAR_PYTHON=sys.executable)
        assert "Pipeline completed" in run(APP, "run", "--dry-run", f"--agent={agent}", "sample")
    latest = (state / "runs/latest").resolve(strict=True)
    assert (latest / "run.json").is_file()
    run(APP, "run", "--dry-run", "--fresh-context", f"--run-id={latest.name}")
    run(APP, "run", "--dry-run", "--ci-init", "sample")
    assert (state / "runs/latest/ci-init/inputs").is_dir()
    queue = project / "tasks.queue"
    queue.write_text("sample|owner/sample|Go|ref\n")
    # Skip the scheduler's external polling delays for this dry run only.
    timer = project / "sleep"
    timer.write_text("#!/bin/sh\nexit 0\n")
    timer.chmod(0o755)
    assert "Dry=1" in run(
        APP, "batch", "--queue", queue, "--dry-run", "--workers", "1", PATH=f"{project}:{os.environ['PATH']}"
    )
    assert (state / "logs/scheduler").is_dir()
    assert not (project / "runs").exists()
    assert not (BUNDLE / "runs").exists()
    print("CLI, all adapters, dry runs, resume, CI initialization and batch passed.", flush=True)
    if "--setup" in sys.argv:
        # A fake CLI exercises local skill installation without any user profile.
        binary = home / "bin"
        binary.mkdir()
        codex = binary / "codex"
        codex.write_text("""#!/bin/sh
set -eu
test "$1" = mcp && test "$2" = add || exit 1
mkdir -p "$HOME/.codex"
printf '[mcp_servers.%s]\\ncommand = "%s"\\nargs = ["%s"]\\n[mcp_servers.%s.env]\\nSPECULAR_ROOT = "%s"\\n' \\
  "$3" "$7" "$8" "$3" "${5#SPECULAR_ROOT=}" >> "$HOME/.codex/config.toml"
""")
        codex.chmod(0o755)
        os.environ["PATH"] = str(binary) + os.pathsep + os.environ["PATH"]
        isolated = home / "custom data"
        blocked = subprocess.run(
            [APP, "run", "--agent=codex", "--run-id=no-tools", "sample"],
            input="",
            text=True,
            capture_output=True,
            timeout=20,
            env={**os.environ, "SPECULAR_HOME": str(isolated)},
        )
        assert blocked.returncode and "setup --tools-only" in blocked.stderr, blocked
        assert not isolated.exists() and not (home / ".codex").exists()
        # Decline any other CLIs on the runner, in setup's prompt order.
        answers = ("n\n" if shutil.which("claude") else "") + "y\nlocal\ny\n" + "n\n" * 6
        for _ in range(2):
            assert "Setup completed." in run(APP, "setup", stdin=answers, timeout=600)
            assert (project / ".agents/skills/code-analysis/SKILL.md").is_file()
        (runtime,) = (state / "runtime").iterdir()
        assert len(runtime.name) == 16 and runtime.name.isalnum()
        check_upgrade(runtime, project)
        tool_checks(runtime)
        analysis_check(home, project, runtime)
        print("Setup, repeat setup, local skills, MCP, SANY, CFA and TLC passed.")


if __name__ == "__main__":
    original = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="specular home ") as temp:
        try:
            smoke(Path(temp).resolve())
        finally:
            os.chdir(original)
