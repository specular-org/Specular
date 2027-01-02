"""Behavior tests for the Claude Code adapter (claude_code.py)."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, TypedDict
from unittest import mock

from specular.adapters import claude_code
from specular.adapters.utils.resume import SESSION_CHANGED_RC, capture_session_id
from specular.adapters.utils.transient import TRANSIENT_FAILURE_RC

from .harness import (
    _VOLATILE,
    CLAUDE_JSON,
    CLAUDE_PY,
    AdapterCase,
    AdapterRun,
    failing_sink,
)

# Claude Code 2.1.316's final result for a real-time cyber safeguard block
# (stop_reason=refusal, is_error=true; IDs sanitized).
CLAUDE_CYBER_REFUSAL = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "claude-cyber-refusal.result.json").read_text(encoding="utf-8")
)


def _claude_cost_state(session_id: str, total: float, models: dict[str, Any]) -> str:
    """A transcript cost-state line with every field Claude Code requires to restore it."""
    fields = ("totalAPIDuration", "totalAPIDurationWithoutRetries", "totalToolDuration", "totalDuration")
    record = {
        "type": "cost-state",
        "sessionId": session_id,
        "totalCostUSD": total,
        **dict.fromkeys(fields, 1000),
        "totalLinesAdded": 0,
        "totalLinesRemoved": 0,
        "startTime": 1793978192556,
        "modelUsage": {
            name: {
                "inputTokens": 0,
                "cacheReadInputTokens": 0,
                "cacheCreationInputTokens": 0,
                "webSearchRequests": 0,
                **u,
            }
            for name, u in models.items()
        },
    }
    return json.dumps(record) + "\n"


class SessionCase(TypedDict):
    name: str
    transcript: str | None  # session JSONL to seed, or None to leave absent
    project: str | None  # projects/ entry to seed it in; None = the one Claude derives from cwd
    want: dict[str, int]
    absent: list[str]


class ClaudeCodeAdapter(AdapterCase):
    CMD = [sys.executable, str(CLAUDE_PY)]
    FIXTURE = json.dumps(CLAUDE_JSON)

    def invoke(self, flags: list[str], *, env_extra: dict[str, str] | None = None) -> AdapterRun:
        return self.run_adapter(
            self.CMD, flags, fake_name="claude", fixture_text=self.FIXTURE, record_extra=True, env_extra=env_extra
        )

    def base_flags(self, base: Path) -> list[str]:
        return [self.with_prompt_file(base), f"--log={base}/out.log"]

    def test_native_provider_keeps_run_lock_after_adapter_is_killed(self) -> None:
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                base = self.sandbox()
                flags = self.base_flags(base)
                if streaming:
                    flags.append(f"--resume-state={base}/resume.json")
                self.assert_provider_keeps_run_lock(
                    base,
                    self.CMD,
                    flags,
                    fake_name="claude",
                    fixture_text=self.FIXTURE,
                )

    def test_resume_state_captures_then_resumes_exact_claude_session(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "claude-session-exact"
        fixture = json.dumps({"type": "result", **CLAUDE_JSON, "session_id": session_id})
        flags = [*self.base_flags(base), f"--resume-state={state}"]

        fresh = self.run_adapter(
            self.CMD,
            flags,
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(fresh["returncode"], 0, fresh["stderr"])
        self.assertNotIn("--resume", fresh["argv"])
        self.assertEqual(
            json.loads(state.read_text()),
            {
                "version": 1,
                "adapter": "claude-code",
                "session_id": session_id,
                "cwd": str(base),
                "model": "",
                "effort": "max",
            },
        )

        resumed = self.run_adapter(
            self.CMD,
            flags,
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(resumed["returncode"], 0, resumed["stderr"])
        index = resumed["argv"].index("--resume")
        self.assertEqual(resumed["argv"][index + 1], session_id)

    def test_resume_state_without_progress_uses_hidden_stream_and_captures_init_id(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "claude-init-session"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "system",
                        "subtype": "init",
                        "session_id": session_id,
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        **CLAUDE_JSON,
                        "is_error": True,
                        "terminal_reason": "api_error",
                        "api_error_status": 503,
                        "result": "Request failed.",
                    }
                ),
            ]
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "9", "TMPDIR": str(base)},
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 74, result["stderr"])
        self.assertEqual(result["argv"][result["argv"].index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", result["argv"])
        self.assertEqual(json.loads(state.read_text())["session_id"], session_id)
        self.assertEqual(list(base.glob("specular-claude-activity-*.jsonl")), [])

    def test_session_change_on_resume_stops_the_cli_at_once(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "claude-code",
                    "session_id": "recorded",
                    "cwd": str(base),
                    "model": "",
                    "effort": "max",
                }
            )
        )
        bindir = base / "bin"
        bindir.mkdir()
        # Like `claude --resume --fork-session`: a new ID on the first event, then
        # work that would outlast the test unless the adapter stops it.
        fake = bindir / "claude"
        fake.write_text(
            "#!/bin/bash\n"
            'printf "%s\\n" "$@" > "$ADAPTER_ARGV_FILE"\n'
            "cat > /dev/null\n"
            """printf '%s\\n' '{"type":"system","subtype":"init","session_id":"forked"}'\n"""
            "exec sleep 60\n"
        )
        fake.chmod(0o755)
        started = time.monotonic()
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="claude",
            fixture_text="",
            with_fake=False,
            env_extra={"PATH": f"{bindir}:/usr/bin:/bin"},
            timeout=30,
            run_dir=base,
        )
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result["returncode"], SESSION_CHANGED_RC, result["stderr"])
        self.assertEqual(result["argv"][result["argv"].index("--resume") + 1], "recorded")
        self.assertIn("changed session ID from 'recorded' to 'forked'", result["stderr"])
        self.assertEqual(json.loads(state.read_text())["session_id"], "recorded")

    def test_manual_resume_goes_on_in_the_new_session(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        capture_session_id(state, adapter="claude-code", session_id="recorded", cwd=str(base), effort="max")
        fixture = "\n".join(
            json.dumps(event)
            for event in (
                {"type": "system", "subtype": "init", "session_id": "forked"},
                {"type": "result", **CLAUDE_JSON, "session_id": "forked"},
            )
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="claude",
            fixture_text=fixture,
            env_extra={"SPECULAR_MANUAL_RESUME": "1"},
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["argv"][result["argv"].index("--resume") + 1], "recorded")
        self.assertIn("continued session forked instead of recorded", result["stderr"])
        self.assertEqual(json.loads(state.read_text())["session_id"], "forked")

    def test_resume_state_binding_mismatch_fails_before_claude_launch(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "claude-code",
                    "session_id": "claude-session-exact",
                    "cwd": str(base),
                    "model": "old-model",
                    "effort": "max",
                }
            )
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), "--model=new-model", f"--resume-state={state}"],
            fake_name="claude",
            fixture_text=self.FIXTURE,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 1)
        self.assertIn("invalid resume state", result["stderr"])
        self.assertEqual(result["argv"], [])

    def test_base_command_and_default_effort(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base))
        self.assertEqual(r["returncode"], 0)
        # base argv, in order, then the default effort (CLAUDE_EFFORT unset -> max)
        self.assertEqual(
            r["argv"][:5],
            ["--print", "--dangerously-skip-permissions", "--output-format", "json", "--effort"],
        )
        self.assertIn("--effort", r["argv"])
        self.assertEqual(r["argv"][r["argv"].index("--effort") + 1], "max")

    def test_compatible_cli_gets_the_same_arguments(self) -> None:
        def flags(base: Path) -> list[str]:
            return [*self.base_flags(base), "--model=m1", "--max-budget=5"]

        default = self.invoke(flags(self.sandbox()))
        self.assertEqual(default["returncode"], 0, default["stderr"])
        base = self.sandbox()
        for command in ("mycli", str(base / "bin" / "mycli")):
            with self.subTest(command=command):
                compatible = self.run_adapter(
                    self.CMD,
                    flags(base),
                    fake_name="mycli",
                    fixture_text=self.FIXTURE,
                    record_extra=True,
                    env_extra={"SPECULAR_CLAUDE_COMMAND": command},
                    run_dir=base,
                )
                self.assertEqual(compatible["returncode"], 0, compatible["stderr"])
                self.assertEqual(compatible["argv"], default["argv"])
                self.assertEqual(compatible["configdir"], f"{base}/.claude")

    def test_empty_command_runs_claude(self) -> None:
        r = self.run_adapter(
            self.CMD,
            self.base_flags(self.sandbox()),
            fake_name="claude",
            fixture_text=self.FIXTURE,
            env_extra={"SPECULAR_CLAUDE_COMMAND": ""},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertIn("--print", r["argv"])

    def test_missing_compatible_cli_is_named(self) -> None:
        r = self.run_adapter(
            self.CMD,
            self.base_flags(self.sandbox()),
            fake_name="claude",
            fixture_text=self.FIXTURE,
            env_extra={"SPECULAR_CLAUDE_COMMAND": "no-such-cli"},
        )
        self.assertNotEqual(r["returncode"], 0)
        self.assertIn("claude-code adapter: failed to run no-such-cli:", r["stderr"])
        self.assertEqual(r["argv"], [])

    def test_version_check_runs_only_for_claude(self) -> None:
        for command, calls in (("", [["claude", "--version"]]), ("mycli", [])):
            with self.subTest(command=command):
                with (
                    mock.patch.dict(os.environ, {"SPECULAR_CLAUDE_COMMAND": command}),
                    mock.patch.object(subprocess, "run") as run,
                ):
                    run.return_value.stdout = "2.1.0 (Claude Code)"
                    claude_code._warn_if_project_dir_name_unsupported()
                self.assertEqual([c.args[0] for c in run.call_args_list], calls)

    def test_stop_gate_state_and_settings_use_worker_scope(self) -> None:
        base = self.sandbox()
        target = base / "target"
        gate_scope = base / "finding"
        for path in (target, gate_scope):
            state = path / ".stop-gate"
            state.mkdir(parents=True)
            (state / "blocks").write_text("3\n")

        r = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_PHASE": "bug_confirmation_turn",
                "SPECULAR_WORK_DIR": str(target),
                "SPECULAR_STOP_GATE_WORK_DIR": str(gate_scope),
            },
        )

        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertTrue((target / ".stop-gate" / "blocks").is_file())
        self.assertFalse((gate_scope / ".stop-gate" / "blocks").exists())
        settings = gate_scope / ".stop-gate" / "claude-settings.json"
        self.assertTrue(settings.is_file())
        hook = json.loads(settings.read_text())["hooks"]["Stop"][0]["hooks"][0]
        self.assertTrue(Path(shlex.split(hook["command"])[0]).is_absolute())
        self.assertEqual(r["argv"][r["argv"].index("--settings") + 1], str(settings))

    def test_invalid_switch_value_stops_before_claude_runs(self) -> None:
        for name, value in (("SPECULAR_STOP_GATE", "0"), ("SPECULAR_SANDBOX", "1")):
            with self.subTest(name=name, value=value):
                base = self.sandbox()
                (base / "target").mkdir()
                r = self.invoke(
                    self.base_flags(base),
                    env_extra={"SPECULAR_PHASE": "main", "SPECULAR_WORK_DIR": str(base / "target"), name: value},
                )
                self.assertEqual(r["returncode"], 1)
                self.assertIn(f"{name} must be on or off, not '{value}'.", r["stderr"])
                self.assertEqual(r["argv"], [])

    def test_effort_model_budget_assembled(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--effort=high", "--model=opus", "--max-budget=10"])
        argv = r["argv"]
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "10")

    def test_effort_default_sentinel_skips_flag(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--effort=default"])
        self.assertNotIn("--effort", r["argv"])

    def test_tools_limit_what_the_session_gets(self) -> None:
        self.assertNotIn("--tools", self.invoke(self.base_flags(self.sandbox()))["argv"])
        argv = self.invoke(self.base_flags(self.sandbox()) + ["--tools=Read,Bash"])["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Bash")
        self.assertIn("--strict-mcp-config", argv)

    def test_budget_zero_skips_flag(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--max-budget=0"])
        self.assertNotIn("--max-budget-usd", r["argv"])

    def test_empty_effort_env_still_means_max(self) -> None:
        # bash ${VAR:-default}: an exported-but-empty CLAUDE_EFFORT is still "max".
        base = self.sandbox()
        r = self.invoke(self.base_flags(base), env_extra={"CLAUDE_EFFORT": ""})
        self.assertEqual(r["argv"][r["argv"].index("--effort") + 1], "max")

    def test_explicit_max_wins_over_low_env(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--effort=max"], env_extra={"CLAUDE_EFFORT": "low"})
        self.assertEqual(r["argv"][r["argv"].index("--effort") + 1], "max")

    def test_explicit_empty_model_effort_clear_env(self) -> None:
        base = self.sandbox()
        r = self.invoke(
            self.base_flags(base) + ["--model=", "--effort="],
            env_extra={"CLAUDE_MODEL": "env-model", "CLAUDE_EFFORT": "low"},
        )
        self.assertNotIn("--model", r["argv"])
        self.assertNotIn("--effort", r["argv"])
        self.assertEqual(r["modelenv"], "<unset>")
        self.assertEqual(r["effortenv"], "<unset>")

    def test_alias_sets_config_dir(self) -> None:
        # HOME is run_adapter's own sandbox (returned as r["base"]); the config
        # dir is derived from it, $HOME/.<alias>.
        base = self.sandbox()
        r = self.invoke([self.with_prompt_file(base), f"--log={base}/out.log", "--claude-alias=myprofile"])
        self.assertEqual(r["configdir"], f"{r['base']}/.myprofile")

    def test_default_alias_config_dir(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base))  # no --claude-alias
        self.assertEqual(r["configdir"], f"{r['base']}/.claude")

    def test_prompt_delivered_via_stdin(self) -> None:
        base = self.sandbox()
        r = self.invoke([self.with_prompt_file(base, "hello prompt\n"), f"--log={base}/out.log"])
        self.assertEqual(r["stdin"], "hello prompt\n")

    def test_session_env_stripped_before_spawn(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base), env_extra={"CLAUDECODE": "1"})
        self.assertEqual(r["sessionenv"], "<unset>")

    def test_background_tasks_disabled_by_default(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base))
        self.assertEqual(r["bgtasksenv"], "1")

    def test_explicit_background_tasks_setting_wins(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base), env_extra={"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0"})
        self.assertEqual(r["bgtasksenv"], "0")

    def test_resume_plumbing_environment_is_stripped_before_spawn(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_RESUME_STATE": "/ambient/state",
                "SPECULAR_RESUME_MODEL": "ambient-model",
                "SPECULAR_RESUME_EFFORT": "ambient-effort",
            },
        )
        self.assertEqual(result["resumeenv"], "<unset>|<unset>|<unset>")

    def test_log_and_usage_written(self) -> None:
        base = self.sandbox()
        self.invoke(self.base_flags(base))
        log = base / "out.log"
        usage = base / "out.usage.json"
        self.assertEqual(log.read_text(), "done\n")
        self.assertEqual(json.loads(usage.read_text())["total_cost_usd"], 0.5)

    def test_resumed_session_usage_excludes_earlier_invocations(self) -> None:
        # Claude Code restores a resumed session's saved running totals, so its
        # result also counts earlier invocations. The sidecar keeps this one's.
        session_id = "4c1d2b7e-0000-4000-8000-000000000001"
        saved = {"m": {"inputTokens": 1, "outputTokens": 10, "cacheReadInputTokens": 100, "costUSD": 2.0}}
        running = {"m": {"inputTokens": 3, "outputTokens": 25, "cacheReadInputTokens": 400, "costUSD": 3.5}}
        since = {"m": {"inputTokens": 2, "outputTokens": 15, "cacheReadInputTokens": 300, "costUSD": 1.5}}
        result = {"type": "result", **CLAUDE_JSON, "session_id": session_id, "total_cost_usd": 3.5}
        cases = {
            "since-last-result": (
                {**result, "modelUsage": running, "model_usage_since_last_result": since, "result_index": 0},
                1.5,
            ),
            "restored-cost-state": ({**result, "modelUsage": running}, 1.5),
        }
        for name, (fixture, want) in cases.items():
            with self.subTest(name):
                base = self.sandbox()
                transcript = base / ".claude" / "projects" / "-any-project" / f"{session_id}.jsonl"
                transcript.parent.mkdir(parents=True)
                transcript.write_text(_claude_cost_state(session_id, 2.0, saved))
                state = base / "resume.json"
                state.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "adapter": "claude-code",
                            "session_id": session_id,
                            "cwd": str(base),
                            "model": "",
                            "effort": "max",
                        }
                    )
                )
                run = self.run_adapter(
                    self.CMD,
                    [*self.base_flags(base), f"--resume-state={state}"],
                    fake_name="claude",
                    fixture_text=json.dumps(fixture),
                    record_extra=True,
                    run_dir=base,
                )
                self.assertEqual(run["returncode"], 0, run["stderr"])
                self.assertIn("--resume", run["argv"])
                usage = json.loads((base / "out.usage.json").read_text())
                self.assertEqual(usage["total_cost_usd"], want)
                self.assertEqual(usage["session_total_cost_usd"], 3.5)
                self.assertEqual(usage["usage_scope"], "invocation")
                self.assertEqual(usage["model_usage"]["m"]["outputTokens"], 15)
                self.assertEqual(usage["usage"]["cache_read_input_tokens"], 300)

    def _claude_session_case(self, session_id: str, saved_cost: float | None) -> tuple[Path, Path]:
        base = self.sandbox()
        if saved_cost is not None:
            transcript = base / ".claude" / "projects" / "-any-project" / f"{session_id}.jsonl"
            transcript.parent.mkdir(parents=True)
            saved = {"m": {"inputTokens": 1, "outputTokens": 10, "costUSD": saved_cost}}
            transcript.write_text(_claude_cost_state(session_id, saved_cost, saved))
        state = base / "resume.json"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "claude-code",
                    "session_id": session_id,
                    "cwd": str(base),
                    "model": "",
                    "effort": "max",
                }
            )
        )
        return base, state

    @staticmethod
    def _two_result_stream(session_id: str, saved_cost: float) -> str:
        """init, then results r0 ($2 since start) and r1 ($1 since r0) of one process."""

        def result(index: int, since: float, running: float) -> str:
            return json.dumps(
                {
                    "type": "result",
                    **CLAUDE_JSON,
                    "session_id": session_id,
                    "result_index": index,
                    "total_cost_usd": running,
                    "modelUsage": {"m": {"inputTokens": 1 + index, "outputTokens": 10 + 5 * index, "costUSD": running}},
                    "model_usage_since_last_result": {"m": {"inputTokens": 1, "outputTokens": 5, "costUSD": since}},
                }
            )

        init = json.dumps({"type": "system", "subtype": "init", "session_id": session_id})
        assistant = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}})
        return "\n".join([init, assistant, result(0, 2.0, saved_cost + 2.0), result(1, 1.0, saved_cost + 3.0)])

    def test_resumed_multi_result_stream_counts_every_result(self) -> None:
        session_id = "4c1d2b7e-0000-4000-8000-000000000003"
        cases = {"activity-log": "out.activity.jsonl", "hidden-stream": None}
        if Path("/dev/full").exists():
            # The failed sink keeps only the last result, whose since-last usage
            # misses r0: the restore point must be used instead.
            cases["failed-activity-sink"] = "/dev/full"
        for name, activity in cases.items():
            with self.subTest(name):
                base, state = self._claude_session_case(session_id, 0.5)
                env = {"TMPDIR": str(base)}
                if activity is not None:
                    env["SPECULAR_ACTIVITY_LOG"] = activity if activity.startswith("/") else str(base / activity)
                run = self.run_adapter(
                    self.CMD,
                    [*self.base_flags(base), f"--resume-state={state}"],
                    fake_name="claude",
                    fixture_text=self._two_result_stream(session_id, 0.5),
                    record_extra=True,
                    env_extra=env,
                    run_dir=base,
                    timeout=10,
                )
                self.assertEqual(run["returncode"], 0, run["stderr"])
                usage = json.loads((base / "out.usage.json").read_text())
                self.assertEqual(usage["total_cost_usd"], 3.0)
                self.assertEqual(usage["session_total_cost_usd"], 3.5)
                self.assertNotIn("usage_complete", usage)
                want = "restored_session_totals" if name == "failed-activity-sink" else "model_usage_since_last_result"
                self.assertEqual(usage["cost_basis"], want)

    def test_fresh_multi_result_stream_uses_final_running_total(self) -> None:
        base = self.sandbox()
        session_id = "4c1d2b7e-0000-4000-8000-000000000004"
        run = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={base / 'resume.json'}"],
            fake_name="claude",
            fixture_text=self._two_result_stream(session_id, 0.0),
            record_extra=True,
            env_extra={"TMPDIR": str(base)},
            run_dir=base,
        )
        self.assertEqual(run["returncode"], 0, run["stderr"])
        self.assertNotIn("--resume", run["argv"])
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["total_cost_usd"], 3.0)
        self.assertEqual(usage["cost_basis"], "new_session")

    def test_resumed_session_without_restore_point_has_unknown_cost(self) -> None:
        base = self.sandbox()
        session_id = "4c1d2b7e-0000-4000-8000-000000000002"
        state = base / "resume.json"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "claude-code",
                    "session_id": session_id,
                    "cwd": str(base),
                    "model": "",
                    "effort": "max",
                }
            )
        )
        fixture = {"type": "result", **CLAUDE_JSON, "session_id": session_id, "modelUsage": {"m": {"costUSD": 0.5}}}
        run = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="claude",
            fixture_text=json.dumps(fixture),
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(run["returncode"], 0, run["stderr"])
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertIsNone(usage["total_cost_usd"])
        self.assertFalse(usage["usage_complete"])
        self.assertEqual(usage["session_total_cost_usd"], 0.5)

    def test_specular_activity_uses_stream_json(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "kilo.c"}}]
                        },
                    }
                ),
                json.dumps({"type": "result", **CLAUDE_JSON}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        argv = r["argv"]
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", argv)
        self.assertEqual(activity.read_text(), fixture)
        self.assertEqual((base / "out.log").read_text(), "reading kilo.c\ndone\n")
        self.assertEqual(json.loads((base / "out.raw.json").read_text())["type"], "result")

    def test_stream_json_drops_tool_result_echoes(self) -> None:
        # `user` records replay the full text of every file the agent opened. No
        # consumer reads them, and claude keeps its own session transcript.
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        assistant = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}})
        echo = json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "x" * 4096}]}})
        result = json.dumps({"type": "result", **CLAUDE_JSON})
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text="\n".join([assistant, echo, result]),
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(activity.read_text(), f"{assistant}\n{result}")
        self.assertEqual((base / "out.log").read_text(), "hi\ndone\n")

    def test_stream_json_log_keeps_result_line_structure(self) -> None:
        # agent.log is the human-facing report; collapsing markdown to one line
        # (as `summary` does for the CLI ticker) destroys it.
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        report = "# Findings\n\n1. Bug A\n2. Bug B\n"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps({"type": "result", **CLAUDE_JSON, "result": report}),
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual((base / "out.log").read_text(), "# Findings\n\n1. Bug A\n2. Bug B\n")

    def test_rate_limit_exits_75(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text="you hit your limit for today",
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 75)

    def test_terminal_policy_block_exits_shared_status(self) -> None:
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "is_error": True,
            "terminal_reason": "api_error",
            "api_error_status": 400,
            "result": "This content was flagged for possible cybersecurity risk.",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "1"},
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])

    def test_cyber_safeguard_refusal_exits_shared_status(self) -> None:
        session_id = CLAUDE_CYBER_REFUSAL["session_id"]
        streamed = "\n".join(
            [
                json.dumps({"type": "system", "subtype": "init", "session_id": session_id}),
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Reproducing."}]}}),
                json.dumps(CLAUDE_CYBER_REFUSAL),
            ]
        )
        for mode in ("json", "activity", "resume-state"):
            with self.subTest(mode=mode):
                base = self.sandbox()
                flags = self.base_flags(base)
                env_extra = {"ADAPTER_EXIT_CODE": "1", "TMPDIR": str(base)}
                fixture = json.dumps(CLAUDE_CYBER_REFUSAL)
                if mode == "activity":
                    env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                    fixture = streamed
                elif mode == "resume-state":
                    flags.append(f"--resume-state={base}/resume.json")
                    fixture = streamed
                r = self.run_adapter(
                    self.CMD,
                    flags,
                    fake_name="claude",
                    fixture_text=fixture,
                    record_extra=True,
                    env_extra=env_extra,
                    run_dir=base,
                )
                self.assertEqual(r["returncode"], 76, r["stderr"])
                self.assertIn("provider policy block", r["stderr"])
                self.assertEqual(json.loads((base / "out.usage.json").read_text())["stop_reason"], "refusal")
                if mode == "resume-state":
                    # Policy recovery resumes this exact session.
                    self.assertEqual(json.loads((base / "resume.json").read_text())["session_id"], session_id)

    def test_failed_refusal_without_known_wording_is_a_policy_block(self) -> None:
        base = self.sandbox()
        record = {**CLAUDE_CYBER_REFUSAL, "result": "API Error: the request could not be completed."}
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "1"},
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])

    def test_refusal_keeps_rate_limit_and_transient_precedence(self) -> None:
        # A refusal stop is a policy block only without an API status or a
        # transient diagnostic; otherwise that failure keeps its own recovery.
        cases = (
            ("status-529", 529, "API Error: 529 Overloaded", 74),
            ("status-503", "503", "API Error: Service unavailable.", 74),
            ("status-429", 429, "API Error: 429 rate_limit_error", 75),
            ("transport-null-status", None, "API Error: Connection reset by server.", 74),
            ("null-status", None, "API Error: the request could not be completed.", 76),
        )
        for name, status, text, expected in cases:
            record = {**CLAUDE_CYBER_REFUSAL, "api_error_status": status, "result": text}
            for streaming in (False, True):
                with self.subTest(name, streaming=streaming):
                    base = self.sandbox()
                    env_extra = {"ADAPTER_EXIT_CODE": "1"}
                    if streaming:
                        env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                    r = self.run_adapter(
                        self.CMD,
                        self.base_flags(base),
                        fake_name="claude",
                        fixture_text=json.dumps(record),
                        record_extra=True,
                        env_extra=env_extra,
                        run_dir=base,
                    )
                    self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_quoted_cyber_safeguard_message_is_not_a_policy_block(self) -> None:
        quoted = CLAUDE_CYBER_REFUSAL["result"]
        report = (
            f"The earlier attempt ended with:\n{quoted}\nThe cyber safeguards are unrelated.\nVERDICT: FALSE POSITIVE"
        )
        assistant = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": quoted}]}})
        generic_failure = json.dumps(
            {
                "type": "result",
                **CLAUDE_JSON,
                "is_error": True,
                "terminal_reason": "api_error",
                "api_error_status": 400,
                "result": "API Error: 400 invalid_request_error",
            }
        )
        cases = (
            ("json-success-report", json.dumps({"type": "result", **CLAUDE_JSON, "result": report}), True, "0", 0),
            (
                "stream-assistant-then-success",
                "\n".join([assistant, json.dumps({"type": "result", **CLAUDE_JSON, "result": report})]),
                False,
                "0",
                0,
            ),
            ("stream-assistant-then-generic-failure", "\n".join([assistant, generic_failure]), False, "1", 1),
            (
                "successful-envelope-refusal-stop",
                json.dumps({"type": "result", **CLAUDE_JSON, "stop_reason": "refusal", "result": report}),
                True,
                "0",
                0,
            ),
        )
        for name, fixture, json_mode, native_rc, expected in cases:
            with self.subTest(name):
                base = self.sandbox()
                env_extra = {"ADAPTER_EXIT_CODE": native_rc}
                if not json_mode:
                    env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="claude",
                    fixture_text=fixture,
                    record_extra=True,
                    env_extra=env_extra,
                    run_dir=base,
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])
                self.assertNotIn("provider policy block", r["stderr"])

    def test_plain_safeguard_diagnostic_with_id_trailers_uses_failed_cli_status(self) -> None:
        plain = CLAUDE_CYBER_REFUSAL["result"] + "\n"
        streamed = "\n".join(
            [json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}), plain]
        )
        for streaming, native_rc, expected in ((False, "9", 76), (True, "9", 76), (False, "0", 0), (True, "0", 0)):
            with self.subTest(streaming=streaming, native_rc=native_rc):
                base = self.sandbox()
                env_extra = {"ADAPTER_EXIT_CODE": native_rc}
                if streaming:
                    env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="claude",
                    fixture_text=streamed if streaming else plain,
                    record_extra=True,
                    env_extra=env_extra,
                    run_dir=base,
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_terminal_transient_failure_exits_shared_status(self) -> None:
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "is_error": True,
            "terminal_reason": "api_error",
            "api_error_status": 503,
            "result": "Request failed.",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "9"},
        )
        self.assertEqual(r["returncode"], 74, r["stderr"])

    def test_unreachable_api_server_exits_shared_transient_status(self) -> None:
        # Claude Code labels a request that never reached the API (DNS, refused,
        # unreachable, dropped) api_error=connection_failed, whatever the code.
        def connection_failure(api_error: str, message: str, *, failed: bool = True) -> str:
            record = {
                "type": "result",
                **CLAUDE_JSON,
                "subtype": "success",
                "is_error": failed,
                "terminal_reason": "api_error" if failed else "completed",
                "api_error_status": None,
                "api_error": api_error,
                "result": f"API Error: {message}",
            }
            return json.dumps(record) + "\n"

        cases = (
            ("connection_failed", "Can't reach the API server — check your internet or DNS (ENOTFOUND)", 74),
            ("connection_failed", "No internet route — check your connection or VPN (EHOSTDOWN)", 74),
            ("connection_failed", "Connection dropped (ConnectionClosed)", 74),
            ("tls_untrusted_ca", "Unable to connect to API: SSL error (SELF_SIGNED_CERT_IN_CHAIN)", 1),
        )
        for api_error, message, expected in cases:
            for streaming in (False, True):
                with self.subTest(message=message, streaming=streaming):
                    r = self._failed_run(connection_failure(api_error, message), "1", streaming=streaming)
                    self.assertEqual(r["returncode"], expected, r["stderr"])
        # Only a failed result is retried; a finished one keeps its status.
        finished = connection_failure("connection_failed", "Retried after a dropped connection", failed=False)
        for streaming in (False, True):
            with self.subTest(finished=True, streaming=streaming):
                self.assertEqual(self._failed_run(finished, "0", streaming=streaming)["returncode"], 0)

    def test_policy_block_wins_over_transient_failure(self) -> None:
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "is_error": True,
            "terminal_reason": "api_error",
            "api_error_status": 503,
            "result": "Selected model is at capacity. This content was flagged for possible cybersecurity risk.",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "9"},
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])

    def test_native_policy_status_wins_over_structured_transient_failure(self) -> None:
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "is_error": True,
            "terminal_reason": "api_error",
            "api_error_status": 503,
            "result": "Request failed.",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "76"},
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])

    def test_streaming_plain_policy_diagnostic_uses_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}),
                "HTTP 400: This content was flagged for possible cybersecurity risk.",
            ]
        )
        for native_rc, expected in (("9", 76), ("75", 75), ("0", 0)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="claude",
                    fixture_text=fixture,
                    record_extra=True,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": native_rc},
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_successful_stream_terminal_suppresses_later_plain_policy_diagnostic(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps({"type": "result", **CLAUDE_JSON}),
                "HTTP 400: This content was flagged for possible cybersecurity risk.",
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": "9"},
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_streaming_plain_transient_diagnostic_uses_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}),
                "Selected model is at capacity. Please try again.",
            ]
        )
        for native_rc, expected in (("9", 74), ("75", 75), ("76", 76), ("0", 0)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="claude",
                    fixture_text=fixture,
                    record_extra=True,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": native_rc},
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_progress_off_plain_transient_diagnostic_uses_failed_cli_status(self) -> None:
        for native_rc, expected in (("9", 74), ("75", 75), ("76", 76), ("0", 0)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="claude",
                    fixture_text="Selected model is at capacity. Please try again.\n",
                    record_extra=True,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_progress_off_plain_transient_before_success_result_is_not_retryable(self) -> None:
        base = self.sandbox()
        fixture = "\n".join(
            [
                "Selected model is at capacity. Please try again.",
                json.dumps({"type": "result", **CLAUDE_JSON}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "9"},
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_successful_stream_terminal_suppresses_later_plain_transient_diagnostic(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps({"type": "result", **CLAUDE_JSON}),
                "Selected model is at capacity. Please try again.",
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": "9"},
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_structured_transient_followed_by_success_is_recovered(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        failed = {
            "type": "result",
            **CLAUDE_JSON,
            "is_error": True,
            "terminal_reason": "api_error",
            "api_error_status": 503,
            "result": "Selected model is at capacity. Please try again.",
        }
        fixture = "\n".join([json.dumps(failed), json.dumps({"type": "result", **CLAUDE_JSON})])
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_successful_result_quoting_policy_message_is_not_blocked(self) -> None:
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "result": "The old run said output blocked by content filtering policy; the task is now complete.",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_successful_result_quoting_transient_message_is_not_retryable(self) -> None:
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "result": "The old run said the selected model was at capacity; the task is now complete.",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    AUTH_REFRESH_RESULT = {
        "type": "result",
        **CLAUDE_JSON,
        "subtype": "success",
        "is_error": True,
        "terminal_reason": "api_error",
        "result": "Failed to authenticate: OAuth session expired and could not be refreshed",
    }

    def test_failed_credential_refresh_result_exits_auth_refresh_status(self) -> None:
        for streaming in (False, True):
            for native_rc in ("1", "0"):
                with self.subTest(streaming=streaming, native_rc=native_rc):
                    base = self.sandbox()
                    env_extra = {"ADAPTER_EXIT_CODE": native_rc}
                    if streaming:
                        env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                    r = self.run_adapter(
                        self.CMD,
                        self.base_flags(base),
                        fake_name="claude",
                        fixture_text=json.dumps(self.AUTH_REFRESH_RESULT),
                        record_extra=True,
                        env_extra=env_extra,
                    )
                    self.assertEqual(r["returncode"], 72, r["stderr"])
                    self.assertIn("credential refresh failure", r["stderr"])

    def test_refresh_lock_race_result_exits_auth_refresh_status(self) -> None:
        base = self.sandbox()
        record = {
            **self.AUTH_REFRESH_RESULT,
            "result": "Failed to refresh OAuth token: another Claude Code process is refreshing it or exited "
            "mid-refresh. This is usually transient; retry in a minute",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "1"},
        )
        self.assertEqual(r["returncode"], 72, r["stderr"])

    def test_credential_refresh_text_outside_a_failed_diagnostic_is_not_retryable(self) -> None:
        message = self.AUTH_REFRESH_RESULT["result"]
        cases = (
            ("successful-report", {"type": "result", **CLAUDE_JSON, "result": message}, "0", 0),
            (
                "failed-report-quoting",
                {**self.AUTH_REFRESH_RESULT, "result": f"The previous session said: {message}. Fixed now."},
                "1",
                1,
            ),
            (
                "revoked-login",
                {
                    **self.AUTH_REFRESH_RESULT,
                    "result": "Failed to authenticate: OAuth token revoked. Please log in again.",
                },
                "1",
                1,
            ),
        )
        for name, record, native_rc, expected in cases:
            with self.subTest(name=name):
                base = self.sandbox()
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="claude",
                    fixture_text=json.dumps(record),
                    record_extra=True,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_streamed_agent_text_mentioning_refresh_failure_is_not_retryable(self) -> None:
        base = self.sandbox()
        message = self.AUTH_REFRESH_RESULT["result"]
        fixture = "\n".join(
            [
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": message}]}}),
                json.dumps({"type": "result", **CLAUDE_JSON, "is_error": True, "result": "Execution error"}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(base / "out.activity.jsonl"), "ADAPTER_EXIT_CODE": "1"},
        )
        self.assertEqual(r["returncode"], 1, r["stderr"])

    def test_plain_credential_refresh_diagnostic_requires_failed_cli(self) -> None:
        message = self.AUTH_REFRESH_RESULT["result"]
        for streaming in (False, True):
            for native_rc, expected in (("1", 72), ("75", 75), ("0", 0)):
                with self.subTest(streaming=streaming, native_rc=native_rc):
                    base = self.sandbox()
                    env_extra = {"ADAPTER_EXIT_CODE": native_rc}
                    fixture = f"{message}\n"
                    if streaming:
                        env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                        assistant = {"type": "assistant", "message": {"content": [{"type": "text", "text": "x"}]}}
                        fixture = json.dumps(assistant) + "\n" + fixture
                    r = self.run_adapter(
                        self.CMD,
                        self.base_flags(base),
                        fake_name="claude",
                        fixture_text=fixture,
                        record_extra=True,
                        env_extra=env_extra,
                    )
                    self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_transient_classification_wins_over_credential_refresh(self) -> None:
        base = self.sandbox()
        record = {**self.AUTH_REFRESH_RESULT, "api_error_status": 503}
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
            env_extra={"ADAPTER_EXIT_CODE": "1"},
        )
        self.assertEqual(r["returncode"], 74, r["stderr"])

    def test_native_retry_statuses_are_not_passed_through(self) -> None:
        for native_rc in ("72", "74"):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                r = self.invoke(self.base_flags(base), env_extra={"ADAPTER_EXIT_CODE": native_rc})
                self.assertEqual(r["returncode"], 1, r["stderr"])

    def _failed_run(self, fixture_text: str, exit_code: str, *, streaming: bool) -> AdapterRun:
        base = self.sandbox()
        env_extra = {"ADAPTER_EXIT_CODE": exit_code}
        if streaming:
            env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
        return self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=fixture_text,
            record_extra=True,
            env_extra=env_extra,
        )

    def test_failed_cli_reports_its_result_message_on_stderr(self) -> None:
        # Not logged in and an unknown model end in a failed result record;
        # without it on stderr only the phase log shows the reason.
        logged_out = {"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in"}
        no_session = {"type": "result", "subtype": "error_during_execution", "errors": ["No conversation found"]}
        for record, reason in ((logged_out, "Not logged in"), (no_session, "No conversation found")):
            for streaming in (False, True):
                with self.subTest(reason=reason, streaming=streaming):
                    r = self._failed_run(json.dumps(record) + "\n", "1", streaming=streaming)
                    self.assertEqual(r["returncode"], 1)
                    self.assertIn(f"claude-code adapter: CLI exited with status 1: {reason}\n", r["stderr"])

    def test_shortened_errors_message_names_the_file_that_keeps_it(self) -> None:
        # The phase log keeps a result's `result` but not its `errors`.
        message = "No conversation found with session ID: " + "x" * 200
        record = {"type": "result", "subtype": "error_during_execution", "errors": [message]}
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                r = self._failed_run(json.dumps(record) + "\n", "1", streaming=streaming)
                self.assertEqual(r["returncode"], 1)
                named = re.search(r"\.\.\. \(full message in (\S+)\)\n", r["stderr"])
                self.assertIsNotNone(named, r["stderr"])
                assert named is not None
                self.assertTrue(named.group(1).endswith("/out.raw.json"), named.group(1))
                self.assertIn(message, Path(named.group(1)).read_text())

    def test_failed_cli_reports_its_last_plain_line_on_stderr(self) -> None:
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                r = self._failed_run("Warning: retrying\nError: Settings file not found\n", "1", streaming=streaming)
                self.assertEqual(r["returncode"], 1)
                self.assertRegex(
                    r["stderr"],
                    r"claude-code adapter: CLI exited with status 1: Error: Settings file not found "
                    r"\(2 lines; full message in /\S+/out\.log\)\n",
                )

    def test_successful_silent_or_classified_cli_adds_no_failure_line(self) -> None:
        rate_limited = {"type": "result", **CLAUDE_JSON, "is_error": True, "result": "you hit your limit for today"}
        overloaded = {
            "type": "result",
            **CLAUDE_JSON,
            "is_error": True,
            "api_error_status": 529,
            "result": "Overloaded",
        }
        cases = (
            ("success", self.FIXTURE, "0", 0),
            ("silent", "", "1", 1),
            ("rate limit", json.dumps(rate_limited), "1", 75),
            ("transient", json.dumps(overloaded), "1", TRANSIENT_FAILURE_RC),
        )
        for name, fixture, exit_code, expected_rc in cases:
            for streaming in (False, True):
                with self.subTest(case=name, streaming=streaming):
                    r = self._failed_run(fixture, exit_code, streaming=streaming)
                    self.assertEqual(r["returncode"], expected_rc, r["stderr"])
                    self.assertNotIn("CLI exited with status", r["stderr"])

    def test_malformed_errors_field_never_crashes_the_adapter(self) -> None:
        # Claude Code sends `errors` as a list of strings; anything else is
        # ignored rather than iterated, and the CLI's exit status survives.
        for errors in (5, "boom", {"message": "boom"}):
            for streaming in (False, True):
                with self.subTest(errors=errors, streaming=streaming):
                    record = {"type": "result", "subtype": "error_during_execution", "errors": errors}
                    r = self._failed_run(json.dumps(record) + "\n", "3", streaming=streaming)
                    self.assertEqual(r["returncode"], 3, r["stderr"])
                    self.assertNotIn("Traceback", r["stderr"])
                    self.assertNotIn("b; o; o; m", r["stderr"])

    def test_rate_limit_in_stream_result_exits_75(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(
                {"type": "result", **CLAUDE_JSON, "is_error": True, "result": "you hit your limit for today"}
            ),
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 75)

    def test_structured_session_limit_exits_75(self) -> None:
        """Claude 2.1 reports quota exhaustion in a `success` envelope."""
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "subtype": "success",
            "is_error": True,
            "api_error_status": 429,
            "terminal_reason": "api_error",
            "result": "You've hit your session limit · resets 7:50am (UTC)",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 75, r["stderr"])

    def test_structured_429_does_not_depend_on_message_wording(self) -> None:
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "subtype": "success",
            "is_error": True,
            "api_error_status": 429,
            "terminal_reason": "api_error",
            "result": "Quota temporarily unavailable",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 75, r["stderr"])

    def test_api_error_terminal_reason_recognizes_session_limit(self) -> None:
        base = self.sandbox()
        record = {
            "type": "result",
            **CLAUDE_JSON,
            "subtype": "success",
            "is_error": False,
            "api_error_status": None,
            "terminal_reason": "api_error",
            "result": "You've hit your session limit · resets soon",
        }
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(record),
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 75, r["stderr"])

    def test_rate_limit_plain_text_banner_in_stream_exits_75(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text="Claude usage limit reached — you hit your limit for today\n",
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 75)

    def test_rate_limit_phrase_the_agent_merely_read_is_not_a_rate_limit(self) -> None:
        # The stream capture holds everything the agent said and every diagnostic
        # the CLI printed. Only claude's own verdict may trip EX_TEMPFAIL: 75
        # makes the pipeline stop and wait for a reset that never comes.
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        chatter = json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "The old log says: you hit your limit for today"}]},
            }
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text="\n".join([chatter, json.dumps({"type": "result", **CLAUDE_JSON})]),
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_rate_limit_phrase_in_successful_result_is_not_a_rate_limit(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=json.dumps(
                {
                    "type": "result",
                    **CLAUDE_JSON,
                    "is_error": False,
                    "api_error_status": None,
                    "terminal_reason": "completed",
                    "result": "The old log says: You've hit your session limit · resets tomorrow",
                }
            ),
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_prefixed_diagnostic_does_not_make_successful_quote_a_rate_limit(self) -> None:
        base = self.sandbox()
        result = json.dumps(
            {
                "type": "result",
                **CLAUDE_JSON,
                "is_error": False,
                "api_error_status": None,
                "terminal_reason": "completed",
                "result": "The old log says: You've hit your session limit · resets tomorrow",
            }
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=f"benign CLI diagnostic\n{result}\n",
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_readable_log_failure_does_not_drop_stream_but_fails_adapter(self) -> None:
        base = self.sandbox()
        sink, fd = failing_sink(self)
        log = base / "out.log"
        log.symlink_to(sink)
        activity = base / "out.activity.jsonl"
        assistant = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}})
        result = json.dumps({"type": "result", **CLAUDE_JSON})
        fixture = "\n".join([assistant, result])
        r = self.run_adapter(
            self.CMD,
            [self.with_prompt_file(base), f"--log={log}"],
            fake_name="claude",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
            pass_fds=(fd,),
        )
        self.assertEqual(r["returncode"], 1, r["stderr"])
        self.assertIn("readable log", r["stderr"])
        self.assertEqual(activity.read_text(), fixture)
        self.assertEqual(json.loads((base / "out.raw.json").read_text())["result"], "done")

    def test_raw_activity_failure_drains_cli_without_failing_adapter(self) -> None:
        base = self.sandbox()
        activity = base / "bad-activity"
        activity.mkdir()
        log = base / "out.log"
        result = json.dumps({"type": "result", **CLAUDE_JSON})
        r = self.run_adapter(
            self.CMD,
            [self.with_prompt_file(base), f"--log={log}"],
            fake_name="claude",
            fixture_text=result,
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertIn("activity log", r["stderr"])
        self.assertEqual(log.read_text(), "done\n")
        self.assertEqual(json.loads((base / "out.usage.json").read_text())["total_cost_usd"], 0.5)

    def test_raw_activity_failure_preserves_cli_status(self) -> None:
        base = self.sandbox()
        activity = base / "bad-activity"
        activity.mkdir()
        log = base / "out.log"
        r = self.run_adapter(
            self.CMD,
            [self.with_prompt_file(base), f"--log={log}"],
            fake_name="claude",
            fixture_text=json.dumps({"type": "result", **CLAUDE_JSON}),
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": "9"},
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])
        self.assertEqual(log.read_text(), "done\n")

    def test_raw_activity_failure_preserves_rate_limit_detection(self) -> None:
        fixtures = [
            json.dumps({"type": "result", **CLAUDE_JSON, "is_error": True, "result": "you hit your limit for today"}),
            "Claude usage limit reached - you hit your limit for today\n",
        ]
        for fixture in fixtures:
            with self.subTest(structured=fixture.startswith("{")):
                base = self.sandbox()
                activity = base / "bad-activity"
                activity.mkdir()
                log = base / "out.log"
                r = self.run_adapter(
                    self.CMD,
                    [self.with_prompt_file(base), f"--log={log}"],
                    fake_name="claude",
                    fixture_text=fixture,
                    record_extra=True,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
                )
                self.assertEqual(r["returncode"], 75, r["stderr"])

    def test_failed_raw_device_is_not_reopened(self) -> None:
        base = self.sandbox()
        sink, fd = failing_sink(self)
        log = base / "out.log"
        r = self.run_adapter(
            self.CMD,
            [self.with_prompt_file(base), f"--log={log}"],
            fake_name="claude",
            fixture_text=json.dumps({"type": "result", **CLAUDE_JSON}),
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(sink)},
            timeout=3,
            pass_fds=(fd,),
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(log.read_text(), "done\n")
        # The capture must come from the stream, not from reading the failed sink back.
        self.assertEqual(json.loads((base / "out.raw.json").read_text())["result"], "done")

    def test_postprocess_failure_preserves_cli_status(self) -> None:
        for cli_rc, expected in (("0", 1), ("9", 9), ("75", 75)):
            with self.subTest(cli_rc=cli_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                fixture = json.dumps({"type": "result", **CLAUDE_JSON})
                r = self.run_adapter(
                    self.CMD,
                    [self.with_prompt_file(base), f"--log={self.unwritable_log(base)}"],
                    fake_name="claude",
                    fixture_text=fixture,
                    record_extra=True,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": cli_rc},
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])
                self.assertEqual(activity.read_text(), fixture)

    def test_cli_failure_is_propagated(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base), env_extra={"ADAPTER_EXIT_CODE": "9"})
        self.assertEqual(r["returncode"], 9)

    def test_nonutf8_output_degrades_gracefully(self) -> None:
        # deliberate deviation from the bash (which died on non-UTF-8 output):
        # decode with errors="replace" -> exit 0, .usage.json = parse_failed.
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="claude",
            fixture_text=b"\xff\xfe not valid utf-8",
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 0)
        self.assertEqual(json.loads((base / "out.usage.json").read_text()), {"error": "parse_failed"})

    def test_missing_claude_exits_command_not_found(self) -> None:
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                base = self.sandbox()
                env_extra = {"SPECULAR_ACTIVITY_LOG": str(base / "out.activity.jsonl")} if streaming else None
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="claude",
                    fixture_text="",
                    with_fake=False,
                    record_extra=True,
                    env_extra=env_extra,
                )
                self.assertEqual(r["returncode"], 127)
                self.assertEqual(json.loads((base / "out.usage.json").read_text()), {"error": "parse_failed"})
                # Said once, as a launch failure rather than a CLI exit.
                self.assertRegex(r["stderr"], r"\Aclaude-code adapter: failed to run claude: [^\n]*'claude'\n\Z")

    def test_prompt_xor_prompt_file(self) -> None:
        base = self.sandbox()
        r = self.invoke(["--prompt=inline", self.with_prompt_file(base), f"--log={base}/out.log"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("mutually exclusive", r["stderr"])

    def test_neither_prompt_errors(self) -> None:
        base = self.sandbox()
        r = self.invoke([f"--log={base}/out.log"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("one of --prompt or --prompt-file is required", r["stderr"])

    def test_log_required(self) -> None:
        base = self.sandbox()
        r = self.invoke([self.with_prompt_file(base)])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("--log is required", r["stderr"])

    def test_prompt_file_not_found(self) -> None:
        base = self.sandbox()
        r = self.invoke([f"--prompt-file={base}/nope.md", f"--log={base}/out.log"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("prompt file not found", r["stderr"])

    def test_unknown_option(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--bogus"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("unknown option", r["stderr"])

    def test_help(self) -> None:
        r = self.invoke(["--help"])
        self.assertEqual(r["returncode"], 0)
        self.assertIn("claude-code", r["stdout"])
        self.assertIn("--prompt-file", r["stdout"])

    def test_session_usage(self) -> None:
        # non-empty session_id -> _extract_usage rewrites num_turns from the session
        # JSONL. Default fixture uses session_id="", so this is the only coverage.
        assistant = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use"}, {"type": "text"}]}})
        assistant_tool = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use"}]}})
        user = json.dumps({"type": "user", "message": {"content": []}})
        noise = '{"type": "tool_result", "huge": "payload with no assistant marker"}'

        cases: list[SessionCase] = [
            {
                # 2 assistant turns, 2 tool_use total; user/tool_result ignored
                "name": "recomputes-from-transcript",
                "transcript": "\n".join([assistant, user, noise, assistant_tool]) + "\n",
                "project": None,
                "want": {"num_turns": 2, "num_turns_reported": 9, "num_tool_uses": 2},
                "absent": [],
            },
            {
                # a sandboxed launch keeps its session under CLAUDE_CODE_PROJECT_DIR_NAME
                "name": "finds-transcript-in-a-named-project-dir",
                "transcript": "\n".join([assistant, user]) + "\n",
                "project": "specular-sandbox-work-0123456789ab",
                "want": {"num_turns": 1, "num_turns_reported": 9, "num_tool_uses": 1},
                "absent": [],
            },
            {
                # no JSONL on disk -> block skipped, turns untouched
                "name": "missing-transcript-leaves-turns-alone",
                "transcript": None,
                "project": None,
                "want": {"num_turns": 9},
                "absent": ["num_turns_reported", "num_tool_uses"],
            },
        ]
        for tc in cases:
            with self.subTest(tc["name"]):
                sid = "sess-123"
                fixture = dict(CLAUDE_JSON, session_id=sid, num_turns=9)
                usage = self._run_with_session(fixture, transcript=tc["transcript"], project=tc["project"], sid=sid)
                for key, val in tc["want"].items():
                    self.assertEqual(usage[key], val)
                for key in tc["absent"]:
                    self.assertNotIn(key, usage)

    def _run_sandboxed(
        self,
        base: Path,
        sandbox: str | None,
        work_dir: Path,
        flags: tuple[str, ...] = (),
        version: str = "",
        extra_env: dict[str, str] | None = None,
    ) -> tuple[AdapterRun, list[str], str]:
        """Run the adapter through a fake srt backend; return the run, the backend's
        argv (empty when unwrapped) and the CLAUDE_CODE_PROJECT_DIR_NAME claude saw."""
        pre = base / "pre"
        pre.mkdir(exist_ok=True)
        node = pre / "node"
        node.write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s\\n" "$@" > "$SANDBOX_ARGV"\n'
            'while [[ "$1" != "--" ]]; do shift; done\n'
            "shift\n"
            'exec "$@"\n'
        )
        claude = pre / "claude"
        claude.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == --version ]]; then echo "${FAKE_CLAUDE_VERSION:-2.1.318} (Claude Code)"; exit 0; fi\n'
            'printf "%s" "${CLAUDE_CODE_PROJECT_DIR_NAME-<unset>}" > "$PROJECT_NAME_FILE"\n'
            f'exec "{base}/bin/claude" "$@"\n'
        )
        node.chmod(0o755)
        claude.chmod(0o755)
        env = {
            "PATH": f"{pre}:{base}/bin:/usr/bin:/bin",
            "SPECULAR_SANDBOX_BACKEND": str(base / "backend.mjs"),
            "SANDBOX_ARGV": str(base / "sandbox-argv.txt"),
            "PROJECT_NAME_FILE": str(base / "project-name.txt"),
            "SPECULAR_WORK_DIR": str(work_dir),
        }
        if sandbox is not None:
            env["SPECULAR_SANDBOX"] = sandbox
        if version:
            env["FAKE_CLAUDE_VERSION"] = version
        env.update(extra_env or {})
        for name in ("sandbox-argv.txt", "project-name.txt"):
            (base / name).unlink(missing_ok=True)
        run = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), *flags],
            fake_name="claude",
            fixture_text=self.FIXTURE,
            env_extra=env,
            run_dir=base,
        )
        argv_file = base / "sandbox-argv.txt"
        name_file = base / "project-name.txt"
        return (
            run,
            argv_file.read_text().splitlines() if argv_file.exists() else [],
            name_file.read_text() if name_file.exists() else "",
        )

    def test_sandbox_keeps_the_session_in_a_project_dir_of_its_own(self) -> None:
        # Only this work dir's projects/ entry is writable, and it exists before launch.
        for value in ("on", "ON"):
            with self.subTest(sandbox=value):
                base = self.sandbox()
                work = base / "raft_v2" / ".specular-output"  # a pipeline's work dir
                work.mkdir(parents=True)
                run, backend_argv, name = self._run_sandboxed(base, value, work)
                self.assertEqual(run["returncode"], 0, run["stderr"])
                self.assertRegex(name, r"^specular-sandbox-raft-v2-specular-output-[0-9a-f]{12}$")
                project_dir = base / ".claude" / "projects" / name
                self.assertTrue(project_dir.is_dir())
                writes = [backend_argv[i + 1] for i, arg in enumerate(backend_argv) if arg == "--write"]
                self.assertEqual(writes, [str(project_dir)])
                self.assertEqual(run["argv"][:2], ["--print", "--dangerously-skip-permissions"])

    def test_sandbox_project_dir_name_stays_within_claudes_limit(self) -> None:
        # Claude Code ignores a CLAUDE_CODE_PROJECT_DIR_NAME over 64 characters.
        base = self.sandbox()
        work = base / ("long-target-name-" * 4) / ".specular-output"
        work.mkdir(parents=True)
        run, _, name = self._run_sandboxed(base, "on", work)
        self.assertEqual(run["returncode"], 0, run["stderr"])
        self.assertRegex(name, r"^[A-Za-z0-9-]{1,64}$")

    def test_sandbox_project_dir_is_shared_within_a_work_dir_only(self) -> None:
        base = self.sandbox()
        first, second = base / "a", base / "b"
        first.mkdir()
        second.mkdir()
        names = []
        for work in (first, first, second):
            run, _, name = self._run_sandboxed(base, "on", work)
            self.assertEqual(run["returncode"], 0, run["stderr"])
            names.append(name)
        self.assertEqual(names[0], names[1])  # resumes and later phases share it
        self.assertNotEqual(names[0], names[2])

    def test_sandbox_project_dir_follows_the_claude_alias(self) -> None:
        base = self.sandbox()
        run, backend_argv, name = self._run_sandboxed(base, "on", base, ("--claude-alias=work",))
        self.assertEqual(run["returncode"], 0, run["stderr"])
        project_dir = base / ".work" / "projects" / name
        self.assertTrue(project_dir.is_dir())
        self.assertIn(str(project_dir), backend_argv)
        self.assertFalse((base / ".claude").exists())

    def test_sandbox_project_dir_is_granted_by_its_real_path(self) -> None:
        base = self.sandbox()
        real = base / "dotfiles" / "claude"
        real.mkdir(parents=True)
        (base / ".claude").symlink_to(real)
        run, backend_argv, name = self._run_sandboxed(base, "on", base)
        self.assertEqual(run["returncode"], 0, run["stderr"])
        writes = [backend_argv[i + 1] for i, arg in enumerate(backend_argv) if arg == "--write"]
        self.assertEqual(writes, [str(real / "projects" / name)])
        self.assertTrue((real / "projects" / name).is_dir())

    def test_sandbox_warns_when_claude_cannot_name_its_project_dir(self) -> None:
        # Versions before 2.1.234 ignore CLAUDE_CODE_PROJECT_DIR_NAME and lose the session.
        for sandbox, version, warned in (("on", "2.1.233", True), ("on", "2.1.234", False), ("off", "2.1.233", False)):
            with self.subTest(sandbox=sandbox, version=version):
                base = self.sandbox()
                run, _, _ = self._run_sandboxed(base, sandbox, base, version=version)
                self.assertEqual(run["returncode"], 0, run["stderr"])
                self.assertEqual("cannot save its session in the sandbox" in run["stderr"], warned, run["stderr"])

    def test_sandbox_off_leaves_claude_project_dir_alone(self) -> None:
        for value in (None, "off"):
            with self.subTest(sandbox=value):
                base = self.sandbox()
                run, backend_argv, name = self._run_sandboxed(base, value, base)
                self.assertEqual(run["returncode"], 0, run["stderr"])
                self.assertEqual(backend_argv, [])
                self.assertEqual(name, "<unset>")
                self.assertFalse((base / ".claude" / "projects").exists())
                self.assertNotIn("--settings", run["argv"])

    def test_sandbox_keeps_reading_the_launch_dirs_auto_memory(self) -> None:
        base = self.sandbox()
        run, _, _ = self._run_sandboxed(base, "on", base)
        self.assertEqual(run["returncode"], 0, run["stderr"])
        memory = base / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(base)) / "memory"
        settings = json.loads(run["argv"][run["argv"].index("--settings") + 1])
        self.assertEqual(settings, {"autoMemoryDirectory": str(memory)})

    def test_sandbox_memory_setting_joins_the_stop_gate_settings(self) -> None:
        base = self.sandbox()
        work = base / "work"
        work.mkdir()
        run, _, _ = self._run_sandboxed(base, "on", work, extra_env={"SPECULAR_PHASE": "code_analysis"})
        self.assertEqual(run["returncode"], 0, run["stderr"])
        settings_file = work / ".stop-gate" / "claude-settings.json"
        self.assertEqual(run["argv"].count("--settings"), 1)
        self.assertEqual(run["argv"][run["argv"].index("--settings") + 1], str(settings_file))
        settings = json.loads(settings_file.read_text())
        self.assertIn("Stop", settings["hooks"])
        self.assertTrue(settings["autoMemoryDirectory"].endswith("/memory"))

    def test_launch_memory_dir_is_named_after_the_git_root(self) -> None:
        base = self.sandbox()
        repo, plain = base / "repo", base / "plain_dir.v2"
        (repo / "sub").mkdir(parents=True)
        plain.mkdir()
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "init", "-q", str(repo)], check=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        subprocess.run([*git, "-C", str(repo), "worktree", "add", "-q", str(base / "wt")], check=True)
        (base / "link").symlink_to(repo)
        for cwd, root in ((repo / "sub", repo), (base / "wt", repo), (base / "link" / "sub", repo), (plain, plain)):
            with self.subTest(cwd=str(cwd.relative_to(base))):
                key = re.sub(r"[^A-Za-z0-9]", "-", str(root))
                self.assertEqual(claude_code._launch_memory_dir("/cfg", str(cwd)), f"/cfg/projects/{key}/memory")

    def test_sandbox_fails_before_launch_when_project_dir_cannot_be_made(self) -> None:
        base = self.sandbox()
        (base / ".claude").mkdir()
        (base / ".claude" / "projects").write_text("not a directory\n")
        run, backend_argv, _ = self._run_sandboxed(base, "on", base)
        self.assertEqual(run["returncode"], 1)
        self.assertIn("cannot prepare Claude's session directory for the sandbox", run["stderr"])
        self.assertEqual(backend_argv, [])
        self.assertEqual(run["argv"], [])

    def _run_with_session(
        self, fixture: dict[str, Any], *, transcript: str | None, project: str | None, sid: str = ""
    ) -> dict[str, Any]:
        """Run the adapter with HOME==base and the transcript in projects/<project>.
        The cwd has '_' and '.', which Claude turns into '-' in the default name."""
        base = self.sandbox()
        cwd = base / "my_target.v2"
        cwd.mkdir()
        bindir = base / "bin"
        fixture_file = base / "fixture.txt"
        fixture_file.write_text(json.dumps(fixture))
        self._write_fake(bindir, "claude", fixture_file, record_extra=False)
        (base / "prompt.md").write_text("the prompt\n")
        if transcript is not None:
            entry = project or re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
            jsonl = base / ".claude" / "projects" / entry / f"{sid}.jsonl"
            jsonl.parent.mkdir(parents=True)
            jsonl.write_text(transcript)
        env = {k: v for k, v in os.environ.items() if k not in _VOLATILE}
        env["HOME"] = str(base)
        env["PATH"] = f"{bindir}:/usr/bin:/bin"
        proc = subprocess.run(
            self.CMD + [f"--prompt-file={base}/prompt.md", f"--log={base}/out.log"],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        usage: dict[str, Any] = json.loads((base / "out.usage.json").read_text())
        return usage
