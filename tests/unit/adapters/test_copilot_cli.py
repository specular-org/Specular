"""Behavior tests for the GitHub Copilot CLI adapter (copilot-cli.sh)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from .harness import (
    COPILOT_SH,
    REPO_ROOT,
    AdapterCase,
    AdapterRun,
    failing_sink,
)

EVENT_STREAM_COMMAND = [
    sys.executable,
    "-I",
    "-c",
    (
        "import sys; sys.path.insert(0, sys.argv.pop(1)); "
        "from specular.adapters.utils.event_stream import main; "
        "raise SystemExit(main(sys.argv[1:]))"
    ),
    str(REPO_ROOT / "src"),
]


class CopilotAdapter(AdapterCase):
    CMD = ["bash", str(COPILOT_SH)]
    DEFAULT_HELP = "--autopilot"

    def invoke(self, flags: list[str], *, env_extra: dict[str, str] | None = None) -> AdapterRun:
        env = {"COPILOT_HELP_TEXT": self.DEFAULT_HELP}
        env.update(env_extra or {})
        return self.run_adapter(self.CMD, flags, fake_name="copilot", fixture_text="copilot ran\n", env_extra=env)

    def base_flags(self, base: Path) -> list[str]:
        return [self.with_prompt_file(base), f"--log={base}/out.log"]

    def test_failed_cli_reports_the_last_log_lines_on_stderr(self) -> None:
        # Not logged in, an unknown model and similar failures otherwise reach only the phase log,
        # with and without the JSON stream. Copilot's message has several lines, the reason first.
        message = [
            "Error: No authentication information found.",
            "",
            "Copilot can be authenticated with GitHub using an OAuth Token or a Fine-Grained Personal Access Token.",
            "  - Run 'gh auth login' to authenticate with the GitHub CLI",
        ]
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                base = self.sandbox()
                fixture = "\n".join(message) + "\n"
                env_extra = {"ADAPTER_EXIT_CODE": "3", "COPILOT_HELP_TEXT": self.DEFAULT_HELP}
                if streaming:
                    fixture = json.dumps({"type": "session.start", "data": {"sessionId": "session-1"}}) + "\n" + fixture
                    env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                    env_extra["COPILOT_HELP_TEXT"] = "--autopilot\n--output-format\n--stream"
                r = self.run_adapter(
                    self.CMD, self.base_flags(base), fake_name="copilot", fixture_text=fixture, env_extra=env_extra
                )
                self.assertEqual(r["returncode"], 3, r["stderr"])
                shown = self.assert_log_tail_reported(r, "copilot-cli", base / "out.log")
                self.assertEqual(len(shown), 3)
                self.assertIn("Error: No authentication information found.", shown[0])

    def test_log_lines_are_not_reported_for_a_success_or_a_rate_limit(self) -> None:
        base = self.sandbox()
        succeeded = self.invoke(self.base_flags(base))
        self.assertEqual(succeeded["returncode"], 0, succeeded["stderr"])
        rate_limited = self.invoke(self.base_flags(base), env_extra={"ADAPTER_EXIT_CODE": "75"})
        self.assertEqual(rate_limited["returncode"], 75, rate_limited["stderr"])
        for r in (succeeded, rate_limited):
            self.assertNotIn("CLI exited with status", r["stderr"])

    @staticmethod
    def seed_usage(base: Path, session_id: str) -> None:
        root = base / ".copilot"
        root.mkdir()
        with sqlite3.connect(root / "session-store.db") as connection:
            connection.execute(
                """
                CREATE TABLE assistant_usage_events (
                    session_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    copilot_usage_model TEXT,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    cache_read_tokens INTEGER,
                    cache_write_tokens INTEGER,
                    reasoning_tokens INTEGER,
                    total_nano_aiu INTEGER,
                    duration_ms INTEGER
                )
                """
            )
            connection.execute(
                "INSERT INTO assistant_usage_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, "gpt-6-astra", None, 100, 30, 70, 20, 5, 1_200_000_000_000, 400),
            )

    def test_json_stream_collects_usage_by_exact_session_id(self) -> None:
        base = self.sandbox()
        session_id = "10111111-1111-4111-8111-111111111111"
        self.seed_usage(base, session_id)
        fixture = json.dumps({"type": "result", "sessionId": session_id, "exitCode": 0, "usage": {}})
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(base / "out.activity.jsonl"),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                "TMPDIR": str(base),
            },
            run_dir=base,
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        payload = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(payload["agent"], "copilot-cli")
        self.assertEqual(payload["session_id"], session_id)
        self.assertEqual(payload["usage"]["input_tokens"], 10)
        self.assertEqual(payload["usage"]["cached_input_tokens"], 70)
        self.assertEqual(payload["usage"]["cache_write_input_tokens"], 20)
        self.assertEqual(payload["usage"]["output_tokens"], 30)
        self.assertEqual(payload["usage"]["total_tokens"], 130)
        self.assertEqual(payload["request_count"], 1)
        self.assertEqual(payload["ai_credits"], 1200.0)
        self.assertEqual(payload["total_cost_usd"], 12.0)

    def test_missing_usage_database_writes_unavailable_not_zero(self) -> None:
        base = self.sandbox()
        session_id = "20222222-2222-4222-8222-222222222222"
        fixture = json.dumps({"type": "result", "sessionId": session_id, "exitCode": 0, "usage": {}})
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(base / "out.activity.jsonl"),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                "TMPDIR": str(base),
            },
            run_dir=base,
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        payload = json.loads((base / "out.usage.json").read_text())
        self.assertFalse(payload["usage_complete"])
        self.assertEqual(payload["usage"], {})
        self.assertIn("database unavailable", payload["usage_warning"])

    def test_usage_write_failure_preserves_exit_status(self) -> None:
        cases = [
            (75, None, 75),
            (76, None, 76),
            (
                9,
                {
                    "errorType": "model_at_capacity",
                    "message": "Selected model is at capacity. Please try again.",
                    "statusCode": 503,
                },
                74,
            ),
            (0, None, 1),
        ]
        for native_rc, error_data, expected_rc in cases:
            with self.subTest(native_rc=native_rc, expected_rc=expected_rc):
                base = self.sandbox()
                session_id = "30333333-3333-4333-8333-333333333333"
                self.seed_usage(base, session_id)
                (base / "out.usage.json").mkdir()
                events = []
                if error_data is not None:
                    events.append(json.dumps({"type": "session.error", "data": error_data}))
                events.append(json.dumps({"type": "result", "sessionId": session_id, "exitCode": int(native_rc != 0)}))
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="copilot",
                    fixture_text="\n".join(events),
                    env_extra={
                        "ADAPTER_EXIT_CODE": str(native_rc),
                        "SPECULAR_ACTIVITY_LOG": str(base / "out.activity.jsonl"),
                        "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                        "TMPDIR": str(base),
                    },
                    run_dir=base,
                )
                self.assertIn("usage write failed", result["stderr"])
                self.assertEqual(result["returncode"], expected_rc, result["stderr"])

    def test_resume_state_captures_result_id_then_uses_fail_closed_resume(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "11111111-1111-4111-8111-111111111111"
        fixture = json.dumps({"type": "result", "sessionId": session_id, "exitCode": 0, "usage": {}})
        flags = [*self.base_flags(base), f"--resume-state={state}"]
        env = {
            "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream\n--session-id\n--resume",
            "TMPDIR": str(base),
        }

        fresh = self.run_adapter(
            self.CMD,
            flags,
            fake_name="copilot",
            fixture_text=fixture,
            env_extra=env,
            run_dir=base,
        )
        self.assertEqual(fresh["returncode"], 0, fresh["stderr"])
        self.assertNotIn("--session-id", fresh["argv"])
        self.assertNotIn("--resume", fresh["argv"])
        self.assertNotIn("--continue", fresh["argv"])
        self.assertEqual(json.loads(state.read_text())["session_id"], session_id)

        resumed = self.run_adapter(
            self.CMD,
            flags,
            fake_name="copilot",
            fixture_text=fixture,
            env_extra=env,
            run_dir=base,
        )
        self.assertEqual(resumed["returncode"], 0, resumed["stderr"])
        index = resumed["argv"].index("--resume")
        self.assertEqual(resumed["argv"][index + 1], session_id)
        self.assertNotIn("--session-id", resumed["argv"])
        self.assertNotIn("--continue", resumed["argv"])

    def test_temporary_activity_log_name_is_unique(self) -> None:
        # Resuming without an activity log captures the session through a temporary one. macOS
        # mktemp replaces only trailing Xs, so a suffix would name one fixed file that a file
        # left by an earlier or concurrent run blocks. Only macOS can fail this: GNU mktemp accepts a suffix.
        base = self.sandbox()
        (base / "specular-copilot-activity-XXXXXX.jsonl").write_text("")
        state = base / "resume.json"
        session_id = "33333333-3333-4333-8333-333333333333"
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="copilot",
            fixture_text=json.dumps({"type": "result", "sessionId": session_id, "exitCode": 0, "usage": {}}),
            env_extra={
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream\n--session-id\n--resume",
                "TMPDIR": str(base),
            },
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(json.loads(state.read_text())["session_id"], session_id)

    def test_result_only_transient_failure_captures_session_before_resume_status(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "22222222-2222-4222-8222-222222222222"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "session.error",
                        "data": {
                            "errorType": "model_at_capacity",
                            "message": "Selected model is at capacity. Please try again.",
                            "statusCode": 503,
                        },
                    }
                ),
                json.dumps({"type": "result", "sessionId": session_id, "exitCode": 1, "usage": {}}),
            ]
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "ADAPTER_EXIT_CODE": "9",
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream\n--session-id\n--resume",
                "TMPDIR": str(base),
            },
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 74, result["stderr"])
        self.assertEqual(json.loads(state.read_text())["session_id"], session_id)

    def test_structured_rate_limit_code_maps_to_retry_status(self) -> None:
        # Copilot classifies limits in errorType/errorCode; the message text
        # alone need not name them.
        base = self.sandbox()
        session_id = "44444444-4444-4444-8444-444444444444"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "session.error",
                        "data": {
                            "errorType": "rate_limit",
                            "errorCode": "user_weekly_rate_limited",
                            "message": "Sorry, you have reached your weekly limit. Please try again in 3 hours.",
                        },
                    }
                ),
                json.dumps({"type": "result", "sessionId": session_id, "exitCode": 1, "usage": {}}),
            ]
        )
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "ADAPTER_EXIT_CODE": "1",
                "SPECULAR_ACTIVITY_LOG": str(base / "out.activity.jsonl"),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                "TMPDIR": str(base),
            },
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 75, result["stderr"])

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

    def test_resume_only_uses_full_id_never_session_id_or_continue(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "33333333-3333-4333-8333-333333333333"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "copilot-cli",
                    "session_id": session_id,
                    "cwd": str(base),
                    "model": "",
                    "effort": "",
                }
            )
        )
        fixture = "\n".join(
            [
                json.dumps({"type": "session.start", "data": {"sessionId": session_id}}),
                json.dumps({"type": "result", "sessionId": session_id, "exitCode": 0}),
            ]
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream\n--session-id\n--resume",
                "TMPDIR": str(base),
            },
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        index = result["argv"].index("--resume")
        self.assertEqual(result["argv"][index + 1], session_id)
        self.assertNotIn("--session-id", result["argv"])
        self.assertNotIn("--continue", result["argv"])

    def test_resume_state_rejects_non_uuid_before_copilot_launch(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "copilot-cli",
                    "session_id": "session-name-or-prefix",
                    "cwd": str(base),
                    "model": "",
                    "effort": "",
                }
            )
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="copilot",
            fixture_text="unused",
            env_extra={
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--session-id\n--resume",
            },
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 1)
        self.assertIn("not a full UUID", result["stderr"])
        self.assertEqual(result["argv"], [])

    def test_resume_capability_and_binding_fail_closed_before_copilot_launch(self) -> None:
        cases = [
            ("missing-json", "--autopilot\n--resume", "", "JSON output"),
            ("missing-exact-resume", "--autopilot\n--output-format", "", "exact-session resume"),
            ("legacy-resume-only", "--autopilot\n--output-format\n--resume", "", "1.0.51+"),
            ("session-id-only", "--autopilot\n--output-format\n--session-id", "", "1.0.51+"),
            (
                "binding-mismatch",
                "--autopilot\n--output-format\n--session-id\n--resume",
                "--model=new-model",
                "resume state failed",
            ),
        ]
        for name, help_text, extra_flag, diagnostic in cases:
            with self.subTest(name=name):
                base = self.sandbox()
                state = base / "resume.json"
                state.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "adapter": "copilot-cli",
                            "session_id": "44444444-4444-4444-8444-444444444444",
                            "cwd": str(base),
                            "model": "old-model" if extra_flag else "",
                            "effort": "",
                        }
                    )
                )
                flags = [*self.base_flags(base)]
                if extra_flag:
                    flags.append(extra_flag)
                flags.append(f"--resume-state={state}")
                result = self.run_adapter(
                    self.CMD,
                    flags,
                    fake_name="copilot",
                    fixture_text="unused",
                    env_extra={"COPILOT_HELP_TEXT": help_text},
                    run_dir=base,
                )
                self.assertEqual(result["returncode"], 1)
                self.assertIn(diagnostic, result["stderr"])
                self.assertEqual(result["argv"], [])

    def test_stream_session_change_is_fail_closed_before_native_rate_limit(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        original_id = "55555555-5555-4555-8555-555555555555"
        changed_id = "66666666-6666-4666-8666-666666666666"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "copilot-cli",
                    "session_id": original_id,
                    "cwd": str(base),
                    "model": "",
                    "effort": "",
                }
            )
        )
        fixture = "\n".join(
            [
                json.dumps({"type": "session.start", "data": {"sessionId": changed_id}}),
                json.dumps({"type": "session.error", "data": {"statusCode": 429}}),
            ]
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "ADAPTER_EXIT_CODE": "75",
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream\n--session-id\n--resume",
                "TMPDIR": str(base),
            },
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 79, result["stderr"])
        self.assertIn("changed session ID", result["stderr"])
        self.assertEqual(json.loads(state.read_text())["session_id"], original_id)

    def test_session_change_on_resume_stops_the_cli_at_once(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        original_id = "55555555-5555-4555-8555-555555555555"
        changed_id = "66666666-6666-4666-8666-666666666666"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "copilot-cli",
                    "session_id": original_id,
                    "cwd": str(base),
                    "model": "",
                    "effort": "",
                }
            )
        )
        # A new session on the first event, then work that would outlast the test
        # unless the adapter stops it.
        started = time.monotonic()
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="copilot",
            fixture_text=json.dumps({"type": "session.start", "data": {"sessionId": changed_id}}) + "\n",
            env_extra={
                "ADAPTER_LINGER_SECONDS": "60",
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream\n--session-id\n--resume",
                "TMPDIR": str(base),
            },
            timeout=30,
            run_dir=base,
        )
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result["returncode"], 79, result["stderr"])
        self.assertIn("changed session ID", result["stderr"])
        self.assertEqual(json.loads(state.read_text())["session_id"], original_id)

    def test_command_construction(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base))
        self.assertEqual(r["returncode"], 0)
        # --silent suppresses Copilot's stats footer without hiding provider
        # diagnostics written to stderr.
        self.assertEqual(r["argv"], ["-p", "the prompt", "--allow-all", "--autopilot", "--silent"])

    def test_autopilot_requires_supported_cli(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base), env_extra={"COPILOT_HELP_TEXT": "--allow-all"})
        self.assertEqual(r["returncode"], 1)
        self.assertIn("does not advertise it; upgrade Copilot CLI", r["stderr"])
        self.assertEqual(r["argv"], [])  # help probe only; task was never launched

    def test_model_flag_appended(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--model=gpt-5"])
        self.assertEqual(
            r["argv"],
            ["-p", "the prompt", "--allow-all", "--autopilot", "--silent", "--model", "gpt-5"],
        )

    def test_model_from_env(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base), env_extra={"COPILOT_MODEL": "envmodel"})
        self.assertEqual(r["argv"][-2:], ["--model", "envmodel"])
        self.assertEqual(r["modelenv"], "<unset>")

    def test_explicit_empty_model_clears_env(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--model="], env_extra={"COPILOT_MODEL": "envmodel"})
        self.assertNotIn("--model", r["argv"])
        self.assertEqual(r["modelenv"], "<unset>")

    def test_max_turns_maps_to_autopilot_continues(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--max-turns=4"])
        self.assertEqual(r["argv"][-2:], ["--max-autopilot-continues", "4"])

    def test_max_turns_zero_omits_flag(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--max-turns=0"])
        self.assertNotIn("--max-autopilot-continues", r["argv"])

    def test_alias_ignored_and_effort_forwarded(self) -> None:
        base = self.sandbox()
        r = self.invoke(
            self.base_flags(base) + ["--claude-alias=claude", "--effort=high"],
            env_extra={"COPILOT_HELP_TEXT": "  --autopilot\n  --reasoning-effort <level>"},
        )
        self.assertEqual(r["returncode"], 0)
        self.assertEqual(
            r["argv"],
            ["-p", "the prompt", "--allow-all", "--autopilot", "--silent", "--reasoning-effort", "high"],
        )

    def test_effort_alias_fallback(self) -> None:
        base = self.sandbox()
        r = self.invoke(
            self.base_flags(base) + ["--effort=max"],
            env_extra={"COPILOT_HELP_TEXT": "  --autopilot\n  --effort <level>"},
        )
        self.assertEqual(r["returncode"], 0)
        self.assertEqual(r["argv"][-2:], ["--effort", "max"])

    def test_effort_requires_supported_cli(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--effort=high"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("requires Copilot CLI 1.0.4+", r["stderr"])
        self.assertEqual(r["argv"], [])  # help probe only; task was never launched

    def test_explicit_empty_effort_keeps_old_cli_compatible(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--effort="])
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(r["argv"], ["-p", "the prompt", "--allow-all", "--autopilot", "--silent"])

    def test_effort_default_sentinel_skips_flag(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--effort=default"])
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(r["argv"], ["-p", "the prompt", "--allow-all", "--autopilot", "--silent"])

    def test_output_redirected_to_log(self) -> None:
        base = self.sandbox()
        self.invoke(self.base_flags(base))
        self.assertEqual((base / "out.log").read_text(), "copilot ran\n")

    def test_specular_activity_uses_json_stream(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant.message",
                        "data": {"content": "Inspecting input handling."},
                    }
                ),
                json.dumps(
                    {
                        "type": "tool.execution_start",
                        "data": {"toolName": "bash", "arguments": {"command": "pwd"}},
                    }
                ),
                json.dumps({"type": "assistant.message", "data": {"content": "done"}}),
                json.dumps({"type": "result", "exitCode": 0}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base) + ["--effort=high"],
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--reasoning-effort\n--output-format\n--stream",
            },
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertIn("--reasoning-effort", r["argv"])
        self.assertEqual(r["argv"][r["argv"].index("--reasoning-effort") + 1], "high")
        self.assertEqual(r["argv"][-4:], ["--output-format", "json", "--stream", "on"])
        self.assertEqual(activity.read_text(), fixture)
        self.assertEqual(
            (base / "out.log").read_text(),
            "Inspecting input handling.\nrunning pwd\ndone\n",
        )

    def test_old_cli_falls_back_to_plain_stream(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text="old copilot completed\n",
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "COPILOT_HELP_TEXT": "--autopilot\n--stream"},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertNotIn("--output-format", r["argv"])
        self.assertEqual(r["argv"][-2:], ["--stream", "on"])
        self.assertEqual(activity.read_text(), "old copilot completed\n")
        self.assertEqual((base / "out.log").read_text(), "old copilot completed\n")

    def test_old_cli_plain_text_does_not_infer_error_prefixes(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "Tests failed before the fix; they pass now.\nAPI Error: 529 overloaded_error\n"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "COPILOT_HELP_TEXT": "--autopilot\n--stream"},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual((base / "out.log").read_text(), fixture)
        self.assertEqual(activity.read_text(), fixture)

    def test_old_cli_json_shaped_policy_text_is_not_an_error_event(self) -> None:
        fixture = json.dumps(
            {
                "type": "session.error",
                "data": {
                    "errorType": "cyber_policy",
                    "message": "The old run quoted a content policy blocked response.",
                },
            }
        )
        for native_rc in ("0", "9"):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="copilot",
                    fixture_text=fixture,
                    env_extra={
                        "SPECULAR_ACTIVITY_LOG": str(activity),
                        "COPILOT_HELP_TEXT": "--autopilot\n--stream",
                        "ADAPTER_EXIT_CODE": native_rc,
                    },
                )
                self.assertEqual(r["returncode"], int(native_rc), r["stderr"])
                self.assertEqual((base / "out.log").read_text(), fixture + "\n")
                self.assertEqual(activity.read_text(), fixture)

    def test_old_cli_plain_policy_failure_maps_to_shared_status(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "HTTP 400: This content was flagged for possible cybersecurity risk.\n"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--stream",
                "ADAPTER_EXIT_CODE": "9",
            },
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])

    def test_cli_without_stream_support_falls_back_without_new_flags(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text="legacy copilot completed\n",
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "COPILOT_HELP_TEXT": "--autopilot"},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertNotIn("--output-format", r["argv"])
        self.assertNotIn("--stream", r["argv"])
        self.assertEqual(activity.read_text(), "legacy copilot completed\n")
        self.assertEqual((base / "out.log").read_text(), "legacy copilot completed\n")

    def test_plain_stream_updates_raw_activity_before_a_newline(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        log = base / "out.log"
        proc = subprocess.Popen(
            [*EVENT_STREAM_COMMAND, "copilot", str(activity), str(log)],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            self.assertIsNotNone(proc.stdin)
            assert proc.stdin is not None
            proc.stdin.write(b"partial token")
            proc.stdin.flush()

            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if activity.is_file() and activity.read_bytes() == b"partial token":
                    break
                time.sleep(0.01)
            self.assertEqual(activity.read_bytes(), b"partial token")

            proc.stdin.write(b" final\n")
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=2), 0)
            self.assertEqual(activity.read_bytes(), b"partial token final\n")
            self.assertEqual(log.read_text(), "partial token final\n")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_session_error_is_logged_but_cli_owns_status(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "session.error",
                        "data": {
                            "errorType": "rate_limit\u001b[2J",
                            "message": "quota\u001b]0;spoof\u0007 exhausted",
                            "statusCode": 429,
                        },
                    }
                ),
                json.dumps({"type": "assistant.message", "data": {"content": "recovered"}}),
                json.dumps({"type": "result", "exitCode": 0}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
            },
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(
            (base / "out.log").read_text(),
            "adapter error: rate_limit / HTTP 429: quota exhausted\nrecovered\n",
        )

    def test_cli_failure_is_preserved_with_session_error(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = json.dumps({"type": "session.error", "data": {"message": "fatal"}})
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                "ADAPTER_EXIT_CODE": "9",
            },
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_policy_session_error_overrides_native_failure(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = json.dumps(
            {
                "type": "session.error",
                "data": {
                    "errorType": "cyber_policy",
                    "message": "This content was flagged for possible cybersecurity risk.",
                    "statusCode": 400,
                },
            }
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                "ADAPTER_EXIT_CODE": "9",
            },
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])

    def test_transient_session_error_maps_to_resume_status(self) -> None:
        fixture = json.dumps(
            {
                "type": "session.error",
                "data": {
                    "errorType": "model_at_capacity",
                    "message": "Selected model is at capacity. Please try again.",
                    "statusCode": 503,
                },
            }
        )
        for native_rc, expected in (("0", 74), ("9", 74), ("75", 75), ("76", 76)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="copilot",
                    fixture_text=fixture,
                    env_extra={
                        "SPECULAR_ACTIVITY_LOG": str(activity),
                        "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                        "ADAPTER_EXIT_CODE": native_rc,
                    },
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_native_retry_statuses_are_not_passed_through(self) -> None:
        stream = json.dumps({"type": "session.start", "data": {"sessionId": "session-1"}})
        for native_rc in ("72", "74"):
            for streaming in (False, True):
                with self.subTest(native_rc=native_rc, streaming=streaming):
                    base = self.sandbox()
                    env_extra = {"ADAPTER_EXIT_CODE": native_rc}
                    if streaming:
                        env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                        env_extra["COPILOT_HELP_TEXT"] = "--autopilot\n--output-format\n--stream"
                        r = self.run_adapter(
                            self.CMD,
                            self.base_flags(base),
                            fake_name="copilot",
                            fixture_text=stream,
                            env_extra=env_extra,
                        )
                    else:
                        r = self.invoke(self.base_flags(base), env_extra=env_extra)
                    self.assertEqual(r["returncode"], 1, r["stderr"])

    def test_json_stream_plain_policy_diagnostic_uses_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "session.start", "data": {"sessionId": "session-1"}}),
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
                    fake_name="copilot",
                    fixture_text=fixture,
                    env_extra={
                        "SPECULAR_ACTIVITY_LOG": str(activity),
                        "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                        "ADAPTER_EXIT_CODE": native_rc,
                    },
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])
                self.assertNotIn("CLI exited with status", r["stderr"])

    def test_json_stream_plain_transient_diagnostic_uses_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "session.start", "data": {"sessionId": "session-1"}}),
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
                    fake_name="copilot",
                    fixture_text=fixture,
                    env_extra={
                        "SPECULAR_ACTIVITY_LOG": str(activity),
                        "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                        "ADAPTER_EXIT_CODE": native_rc,
                    },
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])
                self.assertNotIn("CLI exited with status", r["stderr"])

    def test_nonstream_transient_failure_uses_failed_log_fallback(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text="Selected model is at capacity. Please try again.\n",
            env_extra={
                "COPILOT_HELP_TEXT": "--autopilot",
                "ADAPTER_EXIT_CODE": "9",
            },
        )
        self.assertEqual(r["returncode"], 74, r["stderr"])
        self.assertNotIn("CLI exited with status", r["stderr"])

    def test_nonstream_typeerror_fetch_failure_uses_failed_log_fallback(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text="TypeError: fetch failed\n",
            env_extra={
                "COPILOT_HELP_TEXT": "--autopilot",
                "ADAPTER_EXIT_CODE": "9",
            },
        )
        self.assertEqual(r["returncode"], 74, r["stderr"])

    def test_old_stream_transient_failure_uses_failed_log_fallback(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text="Selected model is at capacity. Please try again.\n",
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--stream",
                "ADAPTER_EXIT_CODE": "9",
            },
        )
        self.assertEqual(r["returncode"], 74, r["stderr"])

    def test_successful_stream_terminal_suppresses_later_plain_policy_diagnostic(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps({"type": "result", "exitCode": 0}),
                "HTTP 400: This content was flagged for possible cybersecurity risk.",
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                "ADAPTER_EXIT_CODE": "9",
            },
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_policy_session_error_followed_by_success_result_is_recovered(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "session.error",
                        "data": {"errorType": "cyber_policy", "message": "content policy blocked response"},
                    }
                ),
                json.dumps({"type": "assistant.message", "data": {"content": "recovered"}}),
                json.dumps({"type": "result", "exitCode": 0}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text=fixture,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
            },
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_progress_off_failed_policy_diagnostic_exits_shared_status(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text="HTTP 400: output blocked by content filtering policy\n",
            env_extra={"COPILOT_HELP_TEXT": "--autopilot", "ADAPTER_EXIT_CODE": "9"},
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])
        self.assertIn("--silent", r["argv"])

    def test_progress_off_successful_policy_quote_remains_success(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="copilot",
            fixture_text="The old log said output blocked by content filtering policy.\n",
            env_extra={"COPILOT_HELP_TEXT": "--autopilot"},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_text_transcript_quote_before_id_line_is_not_a_policy_block(self) -> None:
        # Copilot's text-mode log is the agent transcript, so a trailing ID
        # line is not a CLI trailer to look past (unlike Claude Code's).
        transcripts = (
            "The earlier run said: This content was flagged for possible cybersecurity risk.\nRequest ID: req_1\n",
            "The earlier run said: Opus 4.8's safeguards flagged this message.\nRequest ID: req_1\n",
        )
        for transcript in transcripts:
            for streaming in (False, True):
                with self.subTest(transcript=transcript, streaming=streaming):
                    base = self.sandbox()
                    env_extra = {"COPILOT_HELP_TEXT": "--autopilot", "ADAPTER_EXIT_CODE": "9"}
                    if streaming:
                        env_extra["SPECULAR_ACTIVITY_LOG"] = str(base / "out.activity.jsonl")
                        env_extra["COPILOT_HELP_TEXT"] = "--autopilot\n--stream"
                    r = self.run_adapter(
                        self.CMD,
                        self.base_flags(base),
                        fake_name="copilot",
                        fixture_text=transcript,
                        env_extra=env_extra,
                        run_dir=base,
                    )
                    self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_readable_log_failure_keeps_raw_stream_and_fails_adapter(self) -> None:
        for cli_rc, expected in (("0", 1), ("9", 9)):
            with self.subTest(cli_rc=cli_rc):
                base = self.sandbox()
                sink, fd = failing_sink(self)
                log = base / "out.log"
                log.symlink_to(sink)
                activity = base / "out.activity.jsonl"
                first = json.dumps({"type": "assistant.message", "data": {"content": "first"}})
                final = json.dumps({"type": "assistant.message", "data": {"content": "final"}})
                fixture = "\n".join([first, final])
                r = self.run_adapter(
                    self.CMD,
                    [self.with_prompt_file(base), f"--log={log}"],
                    fake_name="copilot",
                    fixture_text=fixture,
                    env_extra={
                        "SPECULAR_ACTIVITY_LOG": str(activity),
                        "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
                        "ADAPTER_EXIT_CODE": cli_rc,
                    },
                    pass_fds=(fd,),
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])
                self.assertIn("readable log", r["stderr"])
                self.assertEqual(activity.read_text(), fixture)

    def test_raw_activity_failure_drains_cli_without_failing_adapter(self) -> None:
        base = self.sandbox()
        activity = base / "bad-activity"
        activity.mkdir()
        log = base / "out.log"
        final = json.dumps({"type": "assistant.message", "data": {"content": "final"}})
        r = self.run_adapter(
            self.CMD,
            [self.with_prompt_file(base), f"--log={log}"],
            fake_name="copilot",
            fixture_text=final,
            env_extra={
                "SPECULAR_ACTIVITY_LOG": str(activity),
                "COPILOT_HELP_TEXT": "--autopilot\n--output-format\n--stream",
            },
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertIn("activity log", r["stderr"])
        self.assertEqual(log.read_text(), "final\n")

    def test_log_required(self) -> None:
        base = self.sandbox()
        r = self.invoke([self.with_prompt_file(base)])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("--log is required", r["stderr"])

    def test_prompt_xor_prompt_file(self) -> None:
        base = self.sandbox()
        r = self.invoke(["--prompt=x", self.with_prompt_file(base), f"--log={base}/out.log"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("mutually exclusive", r["stderr"])

    def test_unknown_option(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--bogus"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("unknown option", r["stderr"])

    def test_oversized_prompt_rejected(self) -> None:
        # copilot takes the prompt only as an argv argument (no stdin/prompt-file
        # input into the CLI), so a prompt over MAX_ARG_STRLEN is rejected up front
        # rather than sent to exec, where it would fail with E2BIG and no output.
        base = self.sandbox()
        log = base / "out.log"
        log.write_text("stale output\n")
        r = self.invoke([self.with_prompt_file(base, "x" * 130000), f"--log={base}/out.log"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("the copilot CLI accepts", r["stderr"])
        self.assertEqual(r["argv"], [])  # copilot was never invoked
        self.assertEqual(log.read_text(), r["stderr"])
        self.assertNotIn("stale output", log.read_text())

    SANDBOX_HELP = "--autopilot\n--output-format\n--stream\n--session-id\n--resume"

    def run_sandboxed(
        self, base: Path, flags: list[str], fixture: str, env_extra: dict[str, str] | None = None
    ) -> tuple[AdapterRun, list[str], set[str]]:
        """Run the adapter under SPECULAR_SANDBOX=on with a fake `node` that records
        the backend's arguments and which write paths exist when it starts (srt skips
        a missing one on Linux), then runs the wrapped command. With
        SANDBOX_COPILOT_WRITES set it first writes to the session, as Copilot does."""
        bindir = base / "bin"
        bindir.mkdir(exist_ok=True)
        node = bindir / "node"
        node.write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s\\n" "$@" > "$SANDBOX_ARGS"\n'
            ': > "$SANDBOX_EXISTING"; session=""\n'
            'while [[ "$1" != "--" ]]; do\n'
            '  if [[ "$1" == "--write" ]]; then\n'
            '    [[ -e "$2" ]] && printf "%s\\n" "$2" >> "$SANDBOX_EXISTING"\n'
            '    [[ -n "$session" ]] || session="$2"\n'
            "  fi\n"
            "  shift\n"
            "done\n"
            "shift\n"
            '[[ -z "${SANDBOX_COPILOT_WRITES:-}" ]] || touch "$session/events.jsonl"\n'
            'exec "$@"\n'
        )
        node.chmod(0o755)
        env = {
            "COPILOT_HELP_TEXT": self.SANDBOX_HELP,
            "SPECULAR_SANDBOX": "on",
            "SPECULAR_SANDBOX_BACKEND": "/x/backend.mjs",
            "SPECULAR_WORK_DIR": str(base),
            "SANDBOX_ARGS": str(base / "sandbox-args.txt"),
            "SANDBOX_EXISTING": str(base / "sandbox-existing.txt"),
            "TMPDIR": str(base),
            **(env_extra or {}),
        }
        result = self.run_adapter(
            self.CMD, flags, fake_name="copilot", fixture_text=fixture, env_extra=env, run_dir=base
        )
        args_file, existing = base / "sandbox-args.txt", base / "sandbox-existing.txt"
        return (
            result,
            args_file.read_text().splitlines() if args_file.exists() else [],
            set(existing.read_text().splitlines()) if existing.exists() else set(),
        )

    @staticmethod
    def sandbox_writes(home: Path, session_id: str) -> list[str]:
        store = home / "session-store.db"
        return [
            "/x/backend.mjs",
            "--workspace",
            str(home.parent),
            "--write",
            str(home / "session-state" / session_id),
            "--write",
            str(home / "session-state" / ".session-operation-locks" / f"{session_id}.lock"),
            *(item for suffix in ("", "-wal", "-shm", "-journal") for item in ("--write", f"{store}{suffix}")),
        ]

    def test_sandbox_new_session_writes_only_its_own_state(self) -> None:
        base = self.sandbox()
        home = base / ".copilot"
        other = home / "session-state" / "44444444-4444-4444-8444-444444444444"
        other.mkdir(parents=True)
        result, args, existing = self.run_sandboxed(base, self.base_flags(base), "copilot ran\n")
        self.assertEqual(result["returncode"], 0, result["stderr"])

        # The adapter picks the new session's ID, so only that session is writable;
        # other sessions, which a later run may resume, stay read-only.
        session_id = result["argv"][result["argv"].index("--session-id") + 1]
        self.assertRegex(session_id, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        separator = args.index("--")
        self.assertEqual(args[:separator], self.sandbox_writes(home, session_id))
        self.assertEqual(args[separator + 1 :], ["copilot", *result["argv"]])
        self.assertNotIn(str(other), args)
        # The session's paths exist when the sandbox starts; with no session database
        # yet, the adapter does not create one for Copilot.
        session_dir = home / "session-state" / session_id
        lock = home / "session-state" / ".session-operation-locks" / f"{session_id}.lock"
        self.assertEqual(existing, {str(session_dir), str(lock)})
        self.assertEqual(sorted(p.name for p in home.iterdir()), ["session-state"])
        # Copilot never wrote to the session, so the empty directory is not left behind.
        self.assertFalse(session_dir.exists())
        self.assertTrue(other.is_dir())

    def test_sandbox_keeps_a_session_copilot_wrote(self) -> None:
        base = self.sandbox()
        result, _, _ = self.run_sandboxed(base, self.base_flags(base), "copilot ran\n", {"SANDBOX_COPILOT_WRITES": "1"})
        self.assertEqual(result["returncode"], 0, result["stderr"])
        session_id = result["argv"][result["argv"].index("--session-id") + 1]
        self.assertTrue((base / ".copilot" / "session-state" / session_id / "events.jsonl").is_file())

    def test_sandbox_resume_writes_the_saved_session(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "55555555-5555-4555-8555-555555555555"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "copilot-cli",
                    "session_id": session_id,
                    "cwd": str(base),
                    "model": "",
                    "effort": "",
                }
            )
        )
        fixture = json.dumps({"type": "result", "sessionId": session_id, "exitCode": 0, "usage": {}})
        result, args, _ = self.run_sandboxed(base, [*self.base_flags(base), f"--resume-state={state}"], fixture)
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["argv"][result["argv"].index("--resume") + 1], session_id)
        self.assertNotIn("--session-id", result["argv"])
        self.assertEqual(args[: args.index("--")], self.sandbox_writes(base / ".copilot", session_id))
        # Only a new session's directory is ever removed.
        self.assertTrue((base / ".copilot" / "session-state" / session_id).is_dir())

    def test_sandbox_keeps_the_session_database_writable(self) -> None:
        base = self.sandbox()
        home = base / ".copilot"
        home.mkdir()
        (home / "session-store.db").write_bytes(b"db")
        (home / "session-store.db-wal").write_bytes(b"pending")
        result, args, existing = self.run_sandboxed(base, self.base_flags(base), "copilot ran\n")
        self.assertEqual(result["returncode"], 0, result["stderr"])
        session_id = result["argv"][result["argv"].index("--session-id") + 1]
        self.assertEqual(args[: args.index("--")], self.sandbox_writes(home, session_id))
        # Copilot keeps the database in WAL mode; the WAL files must exist for srt
        # on Linux, and an existing WAL is never truncated.
        store = home / "session-store.db"
        self.assertTrue({str(store), f"{store}-wal", f"{store}-shm"} <= existing)
        self.assertNotIn(f"{store}-journal", existing)
        self.assertEqual((home / "session-store.db-wal").read_bytes(), b"pending")
        self.assertEqual((home / "session-store.db-shm").read_bytes(), b"")
        self.assertFalse((home / "session-store.db-journal").exists())

    def test_sandbox_resolves_a_symlinked_copilot_home(self) -> None:
        base = self.sandbox()
        real = base / "dotfiles" / "copilot"
        real.mkdir(parents=True)
        (base / "link").symlink_to(real)
        result, args, _ = self.run_sandboxed(base, self.base_flags(base), "copilot ran\n", {"COPILOT_HOME": "link"})
        self.assertEqual(result["returncode"], 0, result["stderr"])
        session_id = result["argv"][result["argv"].index("--session-id") + 1]
        writes = args[: args.index("--")]
        self.assertEqual(writes[3:], self.sandbox_writes(real, session_id)[3:])

    def test_sandbox_requires_session_id_support(self) -> None:
        base = self.sandbox()
        result, args, _ = self.run_sandboxed(
            base, self.base_flags(base), "copilot ran\n", {"COPILOT_HELP_TEXT": "--autopilot\n--output-format"}
        )
        self.assertEqual(result["returncode"], 1)
        self.assertIn("SPECULAR_SANDBOX=on requires Copilot CLI --session-id", result["stderr"])
        self.assertEqual(result["argv"], [])
        self.assertEqual(args, [])
        self.assertFalse((base / ".copilot").exists())

    def test_sandbox_off_launches_copilot_directly(self) -> None:
        for value in (None, "off"):
            with self.subTest(sandbox=value):
                base = self.sandbox()
                env = {"COPILOT_HELP_TEXT": self.SANDBOX_HELP}
                if value is not None:
                    env["SPECULAR_SANDBOX"] = value
                result = self.run_adapter(
                    self.CMD, self.base_flags(base), fake_name="copilot", fixture_text="copilot ran\n", env_extra=env
                )
                self.assertEqual(result["returncode"], 0, result["stderr"])
                self.assertEqual(result["argv"][:2], ["-p", "the prompt"])
                self.assertNotIn("--session-id", result["argv"])
                self.assertFalse((result["base"] / ".copilot").exists())

    def test_sandbox_on_is_read_in_any_letter_case(self) -> None:
        # utils/sandbox.py reads the value in any letter case when it decides whether
        # to warn that an agent runs without the sandbox, so the adapter must agree.
        for value in ("ON", "On"):
            with self.subTest(sandbox=value):
                base = self.sandbox()
                result, args, _ = self.run_sandboxed(
                    base, self.base_flags(base), "copilot ran\n", {"SPECULAR_SANDBOX": value}
                )
                self.assertEqual(result["returncode"], 0, result["stderr"])
                self.assertEqual(args[:1], ["/x/backend.mjs"])
                self.assertIn("--session-id", result["argv"])

    def test_invalid_switch_value_stops_before_copilot_runs(self) -> None:
        for value in ("1", "true", "yes"):
            with self.subTest(sandbox=value):
                base = self.sandbox()
                result = self.invoke(self.base_flags(base), env_extra={"SPECULAR_SANDBOX": value})
                self.assertEqual(result["returncode"], 1)
                self.assertIn(f"SPECULAR_SANDBOX must be on or off, not '{value}'.", result["stderr"])
                self.assertIn("set SPECULAR_SANDBOX=off or leave it unset", result["stderr"])
                self.assertEqual(result["argv"], [])

    def test_help(self) -> None:
        r = self.invoke(["--help"])
        self.assertEqual(r["returncode"], 0)
        self.assertIn("Adapter: copilot-cli", r["stdout"])
