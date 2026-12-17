"""Security contracts for the top-level setup entrypoint."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from specular import registrations

REPO_ROOT = Path(__file__).resolve().parents[2]
SETUP_SCRIPT = REPO_ROOT / "scripts" / "infra" / "setup.sh"
COPILOT_MCP_HELPER = REPO_ROOT / "scripts" / "infra" / "copilot_mcp.sh"
SKILL_INSTALLER = REPO_ROOT / "src" / "specular" / "skill_install.py"
SETUP_HELP = """\
Usage:
  specular setup [--check | --tools-only]

Install Specular's TLA+ tools, Python environments, agent skills, and MCP integrations.

This interactive command may download dependencies, build local tools, and
update agent configuration.

Options:
  --check       Inspect tools and agent configuration without changes
  --tools-only  Install or repair tools without agent configuration
  -h, --help    Show this help and exit
"""


class TestSetupHelp(unittest.TestCase):
    def make_checkout(self, root: Path) -> tuple[Path, Path, dict[str, str], Path]:
        for relative in (
            Path("specular"),
            Path("src/specular/cli.py"),
            Path("src/specular/rename_check.py"),
            Path("src/specular/adapters/utils/switches.py"),
            Path("scripts/infra/setup.sh"),
        ):
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / relative, destination)

        home = root / "home"
        home.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        sentinel = root / "setup-command-ran"
        stub = bin_dir / "stub"
        stub.write_text('#!/usr/bin/env bash\nprintf "called: %s\\n" "$0" >> "$SETUP_SENTINEL"\n')
        stub.chmod(0o755)
        for command in ("java", "pip3", "wget", "curl", "mvn", "claude", "codex"):
            (bin_dir / command).symlink_to(stub.name)

        env = os.environ.copy()
        env["HOME"] = str(home)
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["SETUP_SENTINEL"] = str(sentinel)
        return root / "specular", root / "scripts/infra/setup.sh", env, sentinel

    def assert_no_setup_side_effects(self, root: Path, env: dict[str, str], sentinel: Path) -> None:
        self.assertFalse(sentinel.exists())
        self.assertEqual(list(Path(env["HOME"]).iterdir()), [])
        for path in (
            root / "lib",
            root / "tools/trace_debugger/.venv",
            root / "tools/spec_analyzer/.venv",
            root / "tools/inv_checking_tool/.venv",
            root / "tools/cfa/target",
            root / ".specular-codex",
            root / ".claude",
            root / ".agents",
            root / ".github",
        ):
            self.assertFalse(path.exists(), path)

    def test_help_exits_before_any_setup_side_effect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher, setup, env, sentinel = self.make_checkout(root)

            for command in (
                ["bash", str(setup), "--help"],
                ["bash", str(setup), "-h"],
                ["bash", str(launcher), "setup", "--help"],
                ["bash", str(launcher), "setup", "-h"],
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        command,
                        cwd=root,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, SETUP_HELP, ""))
                    self.assert_no_setup_side_effects(root, env, sentinel)

    def test_unknown_argument_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher, setup, env, sentinel = self.make_checkout(root)

            for arguments, unexpected in (
                (["--hlep"], "--hlep"),
                ([""], ""),
                (["--help", "extra"], "extra"),
                (["-h", "extra"], "extra"),
                (["", "--hlep"], ""),
            ):
                expected_error = f"specular setup: unexpected argument '{unexpected}'\n\n" + SETUP_HELP
                for command in (
                    ["bash", str(setup), *arguments],
                    ["bash", str(launcher), "setup", *arguments],
                ):
                    with self.subTest(command=command):
                        result = subprocess.run(
                            command,
                            cwd=root,
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=5,
                            check=False,
                        )
                        self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", expected_error))
                        self.assert_no_setup_side_effects(root, env, sentinel)

    def test_python_older_than_310_fails_before_any_setup_side_effect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, setup, env, sentinel = self.make_checkout(root)
            shutil.copy2(COPILOT_MCP_HELPER, root / "scripts/infra/copilot_mcp.sh")
            python = root / "bin" / "python3"
            python.write_text('#!/bin/sh\necho "Python 3.9.6"\nexit 1\n')
            python.chmod(0o755)

            result = subprocess.run(
                ["bash", str(setup)], cwd=root, env=env, capture_output=True, text=True, timeout=5, check=False
            )

            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(
                f"Python 3.10 or newer is required (python3 on PATH is Python 3.9.6 at {python}). "
                "Install Python 3.10 or newer, put it first on PATH, and run specular setup again.",
                result.stdout,
            )
            self.assert_no_setup_side_effects(root, env, sentinel)


class TestSetupAgentDetection(unittest.TestCase):
    AGENT_PROMPTS = {
        "claude": "Install Specular for Claude Code?",
        "codex": "Install Specular for Codex?",
        "copilot": "Install Specular for GitHub Copilot CLI?",
    }
    AGENT_MISSING_MESSAGES = {
        "claude": "Claude Code CLI not found on PATH; skipping.",
        "codex": "Codex CLI not found on PATH; skipping.",
        "copilot": "GitHub Copilot CLI not found on PATH; skipping.",
    }
    AGENT_USER_SKIP_MESSAGES = {
        "claude": "Skipped Claude Code.",
        "codex": "Skipped Codex.",
        "copilot": "Skipped Copilot CLI.",
    }

    def make_checkout(self, root: Path, agents: set[str]) -> tuple[Path, dict[str, str], Path]:
        for relative in (
            Path("scripts/infra/setup.sh"),
            Path("scripts/infra/copilot_mcp.sh"),
        ):
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / relative, destination)

        for relative in (
            Path("tools/trace_debugger"),
            Path("tools/cfa"),
            Path("tools/spec_analyzer"),
            Path("tools/inv_checking_tool"),
            Path("tools/context_control"),
            Path("tools/tlc_tools"),
            Path("skills"),
            Path("lib"),
        ):
            (root / relative).mkdir(parents=True)
        (root / "lib/tla2tools.jar").touch()
        (root / "lib/CommunityModules-deps.jar").touch()
        shutil.copy2(
            REPO_ROOT / "tools/context_control/requirements.txt", root / "tools/context_control/requirements.txt"
        )
        shutil.copy2(REPO_ROOT / "tools/tlc_tools/requirements.txt", root / "tools/tlc_tools/requirements.txt")

        home = root / "home"
        home.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        command_log = root / "commands.log"

        for command in ("dirname", "grep", "head", "mkdir"):
            executable = shutil.which(command)
            if executable is None:
                self.fail(f"required test utility is missing: {command}")
            (bin_dir / command).symlink_to(executable)

        fake_python = bin_dir / "python3"
        fake_python.write_text(
            """#!/bin/bash
printf 'python3' >> "$FAKE_COMMAND_LOG"
printf '\\t%s' "$@" >> "$FAKE_COMMAND_LOG"
printf '\\n' >> "$FAKE_COMMAND_LOG"
if [[ "${1:-}" == "--version" ]]; then
  echo "Python 3.13.0"
elif [[ "${1:-}" == "-I" && "${2:-}" == "-m" && "${3:-}" == "venv" ]]; then
  /bin/mkdir -p "$4/bin"
  /bin/ln -s "$0" "$4/bin/python"
fi
"""
        )
        fake_python.chmod(0o755)

        fake_java = bin_dir / "java"
        fake_java.write_text(
            """#!/bin/bash
if [[ "${1:-}" == "-version" ]]; then
  echo 'openjdk version "21"' >&2
else
  echo "TLA+ fake help"
fi
"""
        )
        fake_java.chmod(0o755)

        for command in ("pip3", "mvn"):
            stub = bin_dir / command
            stub.write_text(
                """#!/bin/bash
printf '%s' "${0##*/}" >> "$FAKE_COMMAND_LOG"
printf '\\t%s' "$@" >> "$FAKE_COMMAND_LOG"
printf '\\n' >> "$FAKE_COMMAND_LOG"
"""
            )
            stub.chmod(0o755)

        for agent in agents:
            stub = bin_dir / agent
            stub.write_text(
                """#!/bin/bash
printf '%s' "${0##*/}" >> "$FAKE_COMMAND_LOG"
printf '\\t%s' "$@" >> "$FAKE_COMMAND_LOG"
printf '\\n' >> "$FAKE_COMMAND_LOG"
"""
            )
            stub.chmod(0o755)

        env = os.environ.copy()
        env.update(
            {
                "FAKE_COMMAND_LOG": str(command_log),
                "HOME": str(home),
                "PATH": str(bin_dir),
            }
        )
        return root / "scripts/infra/setup.sh", env, command_log

    def run_setup(
        self,
        root: Path,
        agents: set[str],
        user_input: str,
        env_extra: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        setup, env, command_log = self.make_checkout(root, agents)
        env.update(env_extra or {})
        result = subprocess.run(
            ["/bin/bash", str(setup)],
            cwd=root,
            env=env,
            input=user_input,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        commands = command_log.read_text() if command_log.exists() else ""
        return result, commands

    def test_missing_agents_are_reported_without_prompting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, commands = self.run_setup(Path(tmp), set(), "")

        self.assertEqual(result.returncode, 0, result.stderr)
        for agent in self.AGENT_PROMPTS:
            self.assertNotIn(self.AGENT_PROMPTS[agent], result.stdout + result.stderr)
            self.assertIn(self.AGENT_MISSING_MESSAGES[agent], result.stdout)
            self.assertNotIn(self.AGENT_USER_SKIP_MESSAGES[agent], result.stdout)
        self.assertNotIn("src/specular/skill_install.py", commands)
        self.assertNotIn("setup_codex_plugin.py", commands)
        self.assertNotIn("claude\tmcp", commands)
        self.assertNotIn("codex\tmcp", commands)
        self.assertNotIn("copilot\tmcp", commands)

    def test_claude_setup_registers_mcp_servers_with_the_configured_cli(self) -> None:
        for command, env_extra in (
            ("claude", {}),
            ("claude", {"SPECULAR_CLAUDE_COMMAND": ""}),
            ("mycli", {"SPECULAR_CLAUDE_COMMAND": "mycli"}),
        ):
            with self.subTest(env=env_extra), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result, commands = self.run_setup(root, {command}, "y\nglobal\n", env_extra)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(commands.count(f"{command}\tmcp\tadd\t--transport\tstdio\t--scope\tuser\t"), 3)
                self.assertIn(f"--target\t{root / 'home/.claude/skills'}", commands)

    def test_custom_command_is_detected_and_used_for_project_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            command = root / "bin/my cli"
            result, commands = self.run_setup(
                root, {command.name}, "y\nlocal\n", {"SPECULAR_CLAUDE_COMMAND": str(command)}
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"Detected agent commands: {command}", result.stdout)
            self.assertEqual(commands.count("my cli\tmcp\tadd\t--transport\tstdio\t--scope\tproject\t"), 3)

    def registration_checkout(self, root: Path, agent: str) -> tuple[Path, dict[str, str]]:
        """Run the full setup driver and real registration helpers, skipping tool downloads."""
        setup, env, _ = self.make_checkout(root, {agent})
        env.pop("SPECULAR_PYTHON", None)
        env["COPILOT_HOME"] = str(root / "home/.copilot")
        shutil.copytree(REPO_ROOT / "src/specular", root / "src/specular", ignore=shutil.ignore_patterns("__pycache__"))
        for helper in ("runtime_setup.py", "setup_agy_mcp_timeout.py"):
            shutil.copy2(SETUP_SCRIPT.parent / helper, setup.parent / helper)
        env["REAL_PYTHON"] = sys.executable
        (root / "bin/python3").write_text(
            "#!/bin/bash\n"
            'case "$*" in *"runtime_setup.py setup "*|*"runtime_setup.py skills "*|*"skill_install.py "*) exit 0;; esac\n'
            'exec "$REAL_PYTHON" "$@"\n'
        )
        return setup, env

    def test_copilot_setup_and_check_use_the_effective_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            setup, env = self.registration_checkout(root, "copilot")
            config = Path(env["COPILOT_HOME"]) / "mcp-config.json"
            config.parent.mkdir()
            (root / "bin/copilot").write_text(
                '#!/bin/bash\ncase "$*" in\n'
                "  --version) echo 1.0.70;;\n"
                '  "mcp list --json") echo "$NORMALIZED";;\n'
                "  *) exit 1;;\nesac\n"
            )
            entries = {name: registrations.expected(root, name) for name in registrations.SERVERS}
            for restricted in (False, True):
                entries["tracedebugger"]["tools"] = [] if restricted else ["*"]
                env["NORMALIZED"] = json.dumps({"mcpServers": entries})
                original = env["NORMALIZED"] if restricted else "{\n// comment\n" + env["NORMALIZED"][1:-1] + ",}"
                config.write_text(original)
                result = subprocess.run(
                    ["/bin/bash", str(setup)], env=env, input="y\nglobal\n", capture_output=True, text=True, timeout=15
                )
                self.assertEqual(result.returncode, 3 if restricted else 0, result.stdout + result.stderr)
                self.assertTrue(registrations.receipt(root, config).is_file())
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual(registrations.diagnose(root, root), restricted)
                self.assertEqual(config.read_text(), original)

    def test_repeat_agy_setup_repairs_only_unset_timeouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            setup, env = self.registration_checkout(root, "agy")
            config = root / "home/.gemini/config/mcp_config.json"
            config.parent.mkdir(parents=True)
            entries = {name: registrations.expected(root, name) for name in registrations.SERVERS}
            entries["spec_analyzer"]["timeoutSeconds"] = 0
            entries["inv_checking_tool"]["timeoutSeconds"] = 60
            config.write_text(json.dumps({"mcpServers": entries}))
            (root / "bin/agy").write_text("#!/bin/bash\nexit 1\n")
            registrations.remember(root, config)
            with patch.dict(os.environ, env, clear=True):
                self.assertTrue(registrations.diagnose(root, root))
            for _ in range(2):
                result = subprocess.run(
                    ["/bin/bash", str(setup)], env=env, input="y\nglobal\n", capture_output=True, text=True, timeout=15
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                entries["tracedebugger"]["timeoutSeconds"] = 1800
                entries["spec_analyzer"]["timeoutSeconds"] = 1800
                self.assertEqual(json.loads(config.read_text())["mcpServers"], entries)
                with patch.dict(os.environ, env, clear=True):
                    self.assertFalse(registrations.diagnose(root, root))

    def test_claude_setup_skips_when_the_configured_cli_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, commands = self.run_setup(Path(tmp), {"claude"}, "", {"SPECULAR_CLAUDE_COMMAND": "mycli"})

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(self.AGENT_MISSING_MESSAGES["claude"], result.stdout)
        self.assertNotIn("\tmcp\tadd", commands)

    def test_opencode_and_pi_setup_include_context_dependencies_and_skills(self) -> None:
        for agent, destination in (("opencode", ".config/opencode/skills"), ("pi", ".pi/agent/skills")):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as tmp:
                result, commands = self.run_setup(Path(tmp), {agent}, "y\n")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("runtime_setup.py\tsetup", commands)
                self.assertIn("src/specular/skill_install.py", commands)
                self.assertIn(destination, commands)
                self.assertIn("registered automatically for incremental runs", result.stdout)

    def test_cursor_setup_installs_skills_and_mcp_servers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result, commands = self.run_setup(root, {"cursor-agent"}, "y\n")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"--target\t{root / 'home/.cursor/skills'}", commands)
        self.assertEqual(commands.count("setup_cursor_mcp.py\t"), 3)
        self.assertIn(str(root / "home/.cursor/mcp.json"), commands)

    def test_kiro_setup_installs_skills_and_mcp_servers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result, commands = self.run_setup(root, {"kiro-cli"}, "y\n")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"--target\t{root / 'home/.kiro/skills'}", commands)
        mcp_adds = [line for line in commands.splitlines() if line.startswith("kiro-cli\tmcp\tadd\t")]
        self.assertEqual(len(mcp_adds), 3)
        for line in mcp_adds:
            self.assertIn("--scope\tglobal", line)
            self.assertNotIn("--force", line)  # an existing entry of that name is left alone
            self.assertIn(f"SPECULAR_ROOT={root}", line)

    def test_agy_setup_installs_skills_in_chosen_scope_and_mcp_servers_with_timeout(self) -> None:
        for scope, destination in (("global", "home/.gemini/config/skills"), ("local", ".agents/skills")):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result, commands = self.run_setup(root, {"agy"}, f"y\n{scope}\n")

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                skill_targets = [line for line in commands.splitlines() if "src/specular/skill_install.py" in line]
                self.assertEqual(len(skill_targets), 1)
                self.assertIn(f"--target\t{root / destination}\t", skill_targets[0] + "\t")
                self.assertNotIn("--shadow-root", skill_targets[0])
                warning = "Local skills are discoverable only when the agent starts in"
                self.assertEqual(warning in result.stdout, scope == "local")
                mcp_adds = [line for line in commands.splitlines() if line.startswith("agy\tmcp\tadd\t")]
                self.assertEqual(len(mcp_adds), 3)
                for line in mcp_adds:
                    self.assertIn(f"--env\tSPECULAR_ROOT={root}", line)
                timeouts = [line for line in commands.splitlines() if "setup_agy_mcp_timeout.py\t" in line]
                self.assertEqual(len(timeouts), 3)
                for line in timeouts:
                    self.assertIn(f"\t{root / 'home/.gemini/config/mcp_config.json'}\t", line)
                    self.assertTrue(line.endswith("\t1800"), line)

    def test_scope_answer_after_an_invalid_one_is_used(self) -> None:
        for agent, destination in (("claude", "home/.claude/skills"), ("agy", "home/.gemini/config/skills")):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result, commands = self.run_setup(root, {agent}, "y\nboth\nglobal\n")

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Please answer global or local.", result.stderr)
                skill_targets = [line for line in commands.splitlines() if "src/specular/skill_install.py" in line]
                self.assertEqual(len(skill_targets), 1)
                self.assertIn(f"--target\t{root / destination}\t", skill_targets[0] + "\t")
                self.assertNotIn("Local skills are discoverable only", result.stdout)

    def test_input_ending_before_an_answer_stops_setup(self) -> None:
        # Claude Code's yes/no question, the agy scope question and the Codex install question.
        for agent, user_input in (("claude", ""), ("agy", "y\n"), ("codex", "")):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as tmp:
                result, commands = self.run_setup(Path(tmp), {agent}, user_input)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Input ended before an answer to:", result.stderr)
                self.assertNotIn("Please answer", result.stdout + result.stderr)
                self.assertNotIn("src/specular/skill_install.py", commands)

    def test_last_answer_without_a_newline_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, commands = self.run_setup(Path(tmp), {"opencode"}, "y")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("src/specular/skill_install.py", commands)

    def test_only_agents_on_path_are_prompted(self) -> None:
        for installed_agent in self.AGENT_PROMPTS:
            with self.subTest(installed_agent=installed_agent), tempfile.TemporaryDirectory() as tmp:
                result, _commands = self.run_setup(Path(tmp), {installed_agent}, "n\n")

                self.assertEqual(result.returncode, 0, result.stderr)
                for agent in self.AGENT_PROMPTS:
                    if agent == installed_agent:
                        self.assertNotIn(self.AGENT_MISSING_MESSAGES[agent], result.stdout)
                        self.assertIn(self.AGENT_USER_SKIP_MESSAGES[agent], result.stdout)
                    else:
                        self.assertIn(self.AGENT_MISSING_MESSAGES[agent], result.stdout)
                        self.assertNotIn(self.AGENT_USER_SKIP_MESSAGES[agent], result.stdout)

    def test_codex_y_keeps_explanation_out_of_branch_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, commands = self.run_setup(Path(tmp), {"codex"}, "y\nglobal\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("y: install skills and register MCP servers separately.", result.stderr)
        self.assertIn("plugin: bundle skills and MCP tools as specular-codex@specular", result.stderr)
        self.assertIn("Rerun specular setup and choose plugin again to update it.", result.stderr)
        self.assertNotIn("legacy", result.stderr.lower())
        self.assertIn("src/specular/skill_install.py", commands)
        self.assertNotIn("setup_codex_plugin.py", commands)
        self.assertEqual(commands.count("codex\tmcp\tadd"), 3)

    def test_incomplete_agent_returns_three_but_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            setup, env, _ = self.make_checkout(root, {"claude", "codex"})
            (root / "bin/claude").write_text("#!/bin/bash\nexit 1\n")
            result = subprocess.run(
                ["/bin/bash", str(setup)],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                input="y\nglobal\ny\nglobal\n",
            )
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("Incomplete agent configuration: claude-code", result.stdout)
        self.assertIn("Configured agents: codex", result.stdout)

    def test_codex_y_supports_project_local_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result, commands = self.run_setup(root, {"codex"}, "y\nlocal\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"--target\t{root / '.agents/skills'}", commands)
        self.assertNotIn("setup_codex_plugin.py", commands)
        self.assertEqual(commands.count("codex\tmcp\tadd"), 3)
        self.assertIn("Local skills are discoverable only when the agent starts in", result.stdout)

    def test_codex_plugin_keeps_explanation_out_of_branch_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, commands = self.run_setup(Path(tmp), {"codex"}, "plugin\ny\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Codex installs plugins for the current profile", result.stderr)
        self.assertIn("Codex does not currently support project-scoped plugin installation.", result.stdout)
        self.assertIn('ask_yn "Continue with profile-wide Codex plugin installation?"', SETUP_SCRIPT.read_text())
        self.assertIn("setup_codex_plugin.py", commands)
        self.assertNotIn("src/specular/skill_install.py", commands)
        self.assertNotIn("codex\tmcp\tadd", commands)
        self.assertIn("Codex plugin configured: specular-codex@specular", result.stdout)
        self.assertIn("Rerun specular setup and choose 'plugin' again", result.stdout)

    def test_codex_plugin_can_be_declined_without_profile_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, commands = self.run_setup(Path(tmp), {"codex"}, "plugin\nn\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Codex does not currently support project-scoped plugin installation.", result.stdout)
        self.assertIn("Skipped Codex plugin installation.", result.stdout)
        self.assertIn("choose 'y', then choose 'local'", result.stdout)
        self.assertNotIn("setup_codex_plugin.py", commands)
        self.assertNotIn("src/specular/skill_install.py", commands)
        self.assertNotIn("codex\tmcp", commands)


class TestSetupPythonIsolation(unittest.TestCase):
    def test_setup_invokes_trusted_installers_in_isolated_mode(self) -> None:
        setup = SETUP_SCRIPT.read_text()
        copilot_mcp = COPILOT_MCP_HELPER.read_text()

        self.assertIn('cd "$PROJECT_ROOT"', setup)
        self.assertIn('source "$SCRIPT_DIR/copilot_mcp.sh"', setup)
        self.assertIn('python3 -I "$PROJECT_ROOT/src/specular/skill_install.py"', setup)
        self.assertIn('python3 -I "$SCRIPT_DIR/setup_codex_plugin.py"', setup)
        self.assertIn('python3 -I -B "$SCRIPT_DIR/runtime_setup.py"', setup)
        manager = (REPO_ROOT / "src/specular/runtime.py").read_text()
        self.assertIn('sys.executable, "-I", "-m", "venv"', manager)
        self.assertIn('str(self.output(name)), "-I", "-m", "pip"', manager)
        self.assertIn('--shadow-root "$CLAUDE_USER_CONFIG_DIR/skills"', setup)
        self.assertIn('COPILOT_USER_CONFIG_DIR="${COPILOT_HOME:-$HOME/.copilot}"', setup)
        self.assertIn('--shadow-root "$COPILOT_USER_CONFIG_DIR/skills"', setup)
        self.assertIn('--legacy-root "$HOME/.github/skills"', setup)
        self.assertIn('COPILOT_HOME="$config_dir" copilot mcp add', copilot_mcp)
        self.assertIn("copilot --version </dev/null", copilot_mcp)
        self.assertIn('"$server_path" </dev/null 2>&1', copilot_mcp)
        self.assertIn('python3 -I -B "$script_dir/runtime_setup.py" copilot-status', copilot_mcp)
        self.assertNotIn("copilot mcp remove", copilot_mcp)
        self.assertNotIn("python3 -m specular.skill_install", setup)

    def test_skill_installer_ignores_hostile_cwd_and_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attacker = root / "attacker"
            source = root / "source"
            target = root / "target"
            marker = root / "hijacked"
            # Both the current and the pre-rename package names must stay unreachable.
            attacker_packages = [attacker / "specular", attacker / "specula"]
            for attacker_package in attacker_packages:
                attacker_package.mkdir(parents=True)
            source_skill = source / "code_analysis"
            source_skill.mkdir(parents=True)
            (source_skill / "SKILL.md").write_text(
                "---\nname: code-analysis\ndescription: test\n---\n\nInstructions.\n"
            )
            (attacker / "pathlib.py").write_text(
                f"with open({str(marker)!r}, 'w') as stream:\n    stream.write('pathlib')\n"
            )
            for attacker_package in attacker_packages:
                (attacker_package / "__init__.py").write_text("")
                (attacker_package / "skill_install.py").write_text(
                    f"with open({str(marker)!r}, 'w') as stream:\n    stream.write({attacker_package.name!r})\n"
                )

            env = os.environ.copy()
            env["PYTHONPATH"] = str(attacker)
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(SKILL_INSTALLER),
                    "--source",
                    str(source),
                    "--target",
                    str(target),
                ],
                cwd=attacker,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(marker.exists())
            self.assertEqual((target / "code-analysis").resolve(), source_skill.resolve())


if __name__ == "__main__":
    unittest.main()
