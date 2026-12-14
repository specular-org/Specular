"""Unit tests for src/specular/stop_gate.py — the completion gate.

Pins the decision tree (fail-open, BLOCKED.md surrender, fuse, live-pid
detection, per-phase deliverable contracts) and the by-path CLI entry points
(claude/codex/agy hook wire contract, accept exit codes).

stdlib unittest, no pytest needed:

    python3 -m unittest discover -s tests/unit -v
"""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))
from specular import stop_gate as sg  # noqa: E402

GATE = SRC / "specular" / "stop_gate.py"


class GateCase(unittest.TestCase):
    """Base: a fresh work dir per test and a clean gate environment."""

    def setUp(self) -> None:
        import tempfile

        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.wd = Path(self._td.name).resolve()
        (self.wd / "spec").mkdir()
        for var in ("SPECULAR_STOP_GATE", "SPECULAR_STOP_GATE_CAP", "SPECULAR_STOP_GATE_WORK_DIR"):
            self._stash(var)

    def _stash(self, var: str) -> None:
        old = os.environ.pop(var, None)
        if old is None:
            self.addCleanup(os.environ.pop, var, None)
        else:
            self.addCleanup(os.environ.__setitem__, var, old)

    # helpers
    def deliver(self, phase: str = "spec_validation", text: str = "# report\n") -> None:
        (self.wd / sg.CONTRACTS[phase]).write_text(text)

    def run_hook(
        self,
        flavor: str,
        phase: str = "spec_validation",
        gate_work_dir: Path | None = None,
        payload: dict[str, object] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("SPECULAR_CONTEXT_")}
        env["SPECULAR_PHASE"] = phase
        env["SPECULAR_WORK_DIR"] = str(self.wd)
        if gate_work_dir is not None:
            env["SPECULAR_STOP_GATE_WORK_DIR"] = str(gate_work_dir)
        env.update(extra_env or {})
        if payload is None:
            payload = {"hook_event_name": "Stop", "stop_hook_active": False}
        r = subprocess.run(
            [sys.executable, str(GATE), flavor],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
        )
        return r.returncode, r.stdout

    def spawn_sleeper(self, pid_file: Path) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(["sleep", "300"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(f"{proc.pid}\n")
        return proc


class TestDecideFailOpen(GateCase):
    def test_no_phase(self) -> None:
        allow, _ = sg.decide("", self.wd)
        self.assertTrue(allow)

    def test_missing_work_dir(self) -> None:
        allow, _ = sg.decide("spec_validation", self.wd / "nope")
        self.assertTrue(allow)

    def test_off_switch(self) -> None:
        os.environ["SPECULAR_STOP_GATE"] = "off"
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)
        self.assertIn("disabled", reason)

    def test_unknown_phase_no_contract(self) -> None:
        allow, _ = sg.decide("code_analysis", self.wd)
        self.assertTrue(allow)


class TestDeliverableContract(GateCase):
    def test_validation_missing_blocks(self) -> None:
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)
        self.assertIn("bug-report.md", reason)
        self.assertIn("BLOCKED.md", reason)  # the surrender path is taught in-band

    def test_confirmation_missing_blocks(self) -> None:
        allow, reason = sg.decide("bug_confirmation", self.wd)
        self.assertFalse(allow)
        self.assertIn("confirmed-bugs.md", reason)

    def test_empty_deliverable_blocks(self) -> None:
        self.deliver(text="")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)

    def test_present_deliverable_allows(self) -> None:
        self.deliver()
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_whitespace_only_deliverable_blocks(self) -> None:
        # a report of only spaces is a silent quit; st_size > 0 would wave it through
        self.deliver(text="   \n\t\n")
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)
        self.assertIn("bug-report.md", reason)


class TestBlockedSurrender(GateCase):
    def test_blocked_in_spec_allows(self) -> None:
        (self.wd / "spec" / "BLOCKED.md").write_text("tried X, failed because Y\n")
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)
        self.assertIn("declared failure", reason)

    def test_blocked_at_root_allows(self) -> None:
        (self.wd / "BLOCKED.md").write_text("blocked\n")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_empty_blocked_does_not_count(self) -> None:
        (self.wd / "spec" / "BLOCKED.md").write_text("")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)

    def test_whitespace_only_blocked_does_not_count(self) -> None:
        (self.wd / "spec" / "BLOCKED.md").write_text("   \n")
        self.assertIsNone(sg._blocked_file(self.wd))
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)

    def test_blocked_with_live_jobs_allows_but_reports(self) -> None:
        # Surrender is terminal, but never silent about orphaned jobs.
        (self.wd / "spec" / "BLOCKED.md").write_text("stuck\n")
        self.spawn_sleeper(self.wd / "spec" / "output" / "job.out.pid")
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)
        self.assertIn("left behind", reason)
        self.assertIn("job.out.pid", reason)


class TestFuse(GateCase):
    def test_fuse_opens_at_cap(self) -> None:
        (self.wd / sg.STATE_DIRNAME).mkdir()
        (self.wd / sg.STATE_DIRNAME / "blocks").write_text(f"{sg.DEFAULT_CAP}\n")
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)
        self.assertIn("fuse", reason)
        self.assertTrue((self.wd / sg.STATE_DIRNAME / "FAILED-HOOK-CAP").is_file())

    def test_cap_env_override(self) -> None:
        os.environ["SPECULAR_STOP_GATE_CAP"] = "1"
        (self.wd / sg.STATE_DIRNAME).mkdir()
        (self.wd / sg.STATE_DIRNAME / "blocks").write_text("1\n")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_below_cap_still_blocks(self) -> None:
        (self.wd / sg.STATE_DIRNAME).mkdir()
        (self.wd / sg.STATE_DIRNAME / "blocks").write_text(f"{sg.DEFAULT_CAP - 1}\n")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)

    def test_reset_state(self) -> None:
        sd = self.wd / sg.STATE_DIRNAME
        sd.mkdir()
        (sd / "blocks").write_text("3\n")
        (sd / "FAILED-HOOK-CAP").write_text("x\n")
        (sd / "gate.log").write_text("audit\n")
        sg.reset_state(self.wd)
        self.assertFalse((sd / "blocks").exists())
        self.assertFalse((sd / "FAILED-HOOK-CAP").exists())
        self.assertTrue((sd / "gate.log").exists())  # audit trail survives

    def test_reset_cli(self) -> None:
        # the contract shell adapters actually invoke: `stop_gate.py reset <wd>`
        sd = self.wd / sg.STATE_DIRNAME
        sd.mkdir()
        (sd / "blocks").write_text("3\n")
        (sd / "FAILED-HOOK-CAP").write_text("x\n")
        rc = sg.main(["reset", str(self.wd)])
        self.assertEqual(rc, 0)
        self.assertFalse((sd / "blocks").exists())
        self.assertFalse((sd / "FAILED-HOOK-CAP").exists())


class TestLivePids(GateCase):
    def test_live_background_job_blocks(self) -> None:
        self.deliver()  # deliverable present: the pid check must fire first anyway
        self.spawn_sleeper(self.wd / "spec" / "output" / "MC_run1.out.pid")
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)
        self.assertIn("MC_run1.out.pid", reason)
        self.assertIn("wait_for_pid.sh", reason)
        self.assertIn(f"--pid-file {self.wd / 'spec' / 'output' / 'MC_run1.out.pid'}", reason)

    @staticmethod
    def grandparent_pid() -> int:
        out = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(os.getppid())],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        return int(out)

    @staticmethod
    def real_ancestor_chain() -> set[int]:
        chain = {os.getpid()}
        pid = os.getpid()
        for _ in range(32):
            out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            if not out.isdigit():
                break
            ppid = int(out)
            if ppid <= 1:
                break
            chain.add(ppid)
            pid = ppid
        return chain

    def test_live_background_job_at_finding_root_blocks(self) -> None:
        self.deliver()
        self.spawn_sleeper(self.wd / "root-job.pid")
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)
        self.assertIn("root-job.pid", reason)

    def test_dead_pid_allows(self) -> None:
        self.deliver()
        proc = subprocess.Popen(["true"])
        proc.wait()
        pf = self.wd / "spec" / "output" / "done.out.pid"
        pf.parent.mkdir(parents=True)
        pf.write_text(f"{proc.pid}\n")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "needs /proc for start-time")
    def test_reused_pid_skipped(self) -> None:
        # a live pid whose start time postdates the pid-file mtime by more than
        # the tolerance is a reused pid, not the recorded job -> allow the stop
        self.deliver()
        pf = self.wd / "spec" / "output" / "MC_run1.out.pid"
        self.spawn_sleeper(pf)
        old = pf.stat().st_mtime - sg.PID_REUSE_TOLERANCE_S - 100
        os.utime(pf, (old, old))
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_own_agent_pid_at_root_ignored(self) -> None:
        # The launcher writes the phase agent's own pid at the work-dir root;
        # that process is alive while its hook runs and must not self-block.
        self.deliver()
        (self.wd / "spec-validation.pid").write_text(f"{os.getpid()}\n")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_ancestor_pid_ignored_anywhere(self) -> None:
        self.deliver()
        (self.wd / "spec" / "self.pid").write_text(f"{os.getpid()}\n")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_grandparent_pid_ignored(self) -> None:
        # A phase launcher is a deeper ancestor than the agent's parent, so
        # os.getpid() alone does not cover this.
        self.deliver()
        grandparent = self.grandparent_pid()
        (self.wd / "spec-validation.pid").write_text(f"{grandparent}\n")
        allow, reason = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow, reason)

    def test_ancestor_walk_reaches_beyond_self_and_parent(self) -> None:
        ancestors = sg._ancestor_pids()
        self.assertIn(os.getpid(), ancestors)
        self.assertIn(os.getppid(), ancestors)
        self.assertIn(self.grandparent_pid(), ancestors)

    def test_ancestor_walk_covers_the_whole_chain(self) -> None:
        self.assertLessEqual(self.real_ancestor_chain(), sg._ancestor_pids())

    def test_ancestor_walk_without_proc_still_reaches_the_grandparent(self) -> None:
        # Force the non-/proc path on every host, including Linux CI.
        with mock.patch.object(sg, "_proc_ppid", return_value=None):
            ancestors = sg._ancestor_pids()
        self.assertIn(self.grandparent_pid(), ancestors)
        self.assertLessEqual(self.real_ancestor_chain(), ancestors)

    def test_ancestor_walk_builds_the_ps_snapshot_once(self) -> None:
        # One `ps` call for the whole walk, not one per generation.
        real_map = sg._ps_ppid_map()
        with (
            mock.patch.object(sg, "_proc_ppid", return_value=None),
            mock.patch.object(sg, "_ps_ppid_map", return_value=real_map) as snapshot,
        ):
            sg._ancestor_pids()
        self.assertEqual(snapshot.call_count, 1)

    def test_ancestor_walk_degrades_to_self_and_parent(self) -> None:
        with (
            mock.patch.object(sg, "_proc_ppid", return_value=None),
            mock.patch.object(sg, "_ps_ppid_map", return_value={}),
        ):
            ancestors = sg._ancestor_pids()
        self.assertEqual(ancestors, {os.getpid(), os.getppid()})

    def test_ancestor_walk_never_raises(self) -> None:
        # Runs inside a Stop hook, so an unexpected error must not propagate.
        with (
            mock.patch.object(sg, "_proc_ppid", return_value=None),
            mock.patch.object(sg, "_ps_ppid_map", side_effect=OSError("no ps")),
        ):
            self.assertEqual(sg._ancestor_pids(), {os.getpid(), os.getppid()})

    def test_ps_ppid_map_tolerates_unusable_output(self) -> None:
        for stdout in ("", "garbage\n", "1\n", "a b\n"):
            completed = subprocess.CompletedProcess(["ps"], 0, stdout, "")
            with mock.patch("specular.stop_gate.subprocess.run", return_value=completed):
                self.assertEqual(sg._ps_ppid_map(), {})

    def test_ps_ppid_map_parses_pid_ppid_pairs(self) -> None:
        completed = subprocess.CompletedProcess(["ps"], 0, "  10   1\n  20  10\n", "")
        with mock.patch("specular.stop_gate.subprocess.run", return_value=completed):
            self.assertEqual(sg._ps_ppid_map(), {10: 1, 20: 10})

    def test_ps_ppid_map_handles_failure_modes(self) -> None:
        failed = subprocess.CompletedProcess(["ps"], 1, "10 1\n", "")
        with mock.patch("specular.stop_gate.subprocess.run", return_value=failed):
            self.assertEqual(sg._ps_ppid_map(), {})
        for error in (OSError("missing"), subprocess.TimeoutExpired(["ps"], 10)):
            with mock.patch("specular.stop_gate.subprocess.run", side_effect=error):
                self.assertEqual(sg._ps_ppid_map(), {})

    def test_ps_resolved_without_bin_on_path(self) -> None:
        # A hook inherits its CLI's PATH, which need not include /bin.
        grandparent = self.grandparent_pid()  # resolve before stripping PATH
        with (
            mock.patch.dict(os.environ, {"PATH": "/nonexistent"}),
            mock.patch.object(sg, "_proc_ppid", return_value=None),
        ):
            self.assertIsNotNone(sg._ps_executable())
            self.assertIn(grandparent, sg._ancestor_pids())

    def test_ps_executable_prefers_path(self) -> None:
        with mock.patch("specular.stop_gate.shutil.which", return_value="/opt/x/ps"):
            self.assertEqual(sg._ps_executable(), "/opt/x/ps")

    def test_ps_executable_falls_back_to_standard_locations(self) -> None:
        with (
            mock.patch("specular.stop_gate.shutil.which", return_value=None),
            mock.patch("specular.stop_gate.os.access", side_effect=lambda p, _m: p == "/usr/bin/ps"),
        ):
            self.assertEqual(sg._ps_executable(), "/usr/bin/ps")

    def test_no_ps_anywhere_degrades_without_spawning(self) -> None:
        with (
            mock.patch.object(sg, "_ps_executable", return_value=None),
            mock.patch("specular.stop_gate.subprocess.run") as run,
        ):
            self.assertEqual(sg._ps_ppid_map(), {})
        run.assert_not_called()

    def test_cycle_in_ps_snapshot_terminates(self) -> None:
        cycle = {os.getpid(): os.getppid(), os.getppid(): os.getpid()}
        with (
            mock.patch.object(sg, "_proc_ppid", return_value=None),
            mock.patch.object(sg, "_ps_ppid_map", return_value=cycle),
        ):
            ancestors = sg._ancestor_pids()
        self.assertEqual(ancestors, {os.getpid(), os.getppid()})

    def test_garbage_pid_file_ignored(self) -> None:
        self.deliver()
        (self.wd / "spec" / "junk.pid").write_text("not-a-pid\n")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_state_dir_pid_ignored(self) -> None:
        self.deliver()
        sd = self.wd / sg.STATE_DIRNAME
        sd.mkdir()
        self.spawn_sleeper(sd / "x.pid")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_pid_in_pruned_states_dir_ignored(self) -> None:
        # TLC metadirs (states/) can hold millions of files; the scan prunes
        # them, so a pid file in there is invisible by design.
        self.deliver()
        self.spawn_sleeper(self.wd / "spec" / "output" / "states" / "x.out.pid")
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_deep_pid_is_found_without_topology_false_block(self) -> None:
        self.deliver()
        deep = self.wd.joinpath(*(f"d{i}" for i in range(16)))
        self.spawn_sleeper(deep / "x.pid")
        allow, _reason = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)

    def test_deep_empty_repository_does_not_block(self) -> None:
        self.deliver()
        self.wd.joinpath(*(f"d{i}" for i in range(16))).mkdir(parents=True)
        allow, _ = sg.decide("spec_validation", self.wd)
        self.assertTrue(allow)

    def test_real_scan_timeout_blocks_instead_of_assuming_no_jobs(self) -> None:
        self.deliver()
        (self.wd / "child").mkdir()
        with mock.patch.object(sg, "SCAN_TIMEOUT_S", -1.0):
            allow, reason = sg.decide("spec_validation", self.wd)
        self.assertFalse(allow)
        self.assertIn("timed out", reason)

    def test_registered_job_blocks_when_pid_file_is_outside_scan_scope(self) -> None:
        self.deliver()
        outside = self.wd / "states" / "external-log"
        outside.mkdir(parents=True)
        proc = self.spawn_sleeper(outside / "job.out.pid")
        registry = self.wd / sg.STATE_DIRNAME / sg.BACKGROUND_PID_DIRNAME
        registry.mkdir(parents=True)
        (registry / f"{proc.pid}.pid").write_text(f"{proc.pid}\n{outside / 'job.out.pid'}\n")

        allow, reason = sg.decide("spec_validation", self.wd)

        self.assertFalse(allow)
        self.assertIn(f"{proc.pid}.pid", reason)
        self.assertIn(f"--pid {proc.pid}", reason)
        self.assertNotIn("--pid-file", reason)

    def test_registered_job_wait_command_is_executable(self) -> None:
        self.deliver()
        proc = subprocess.Popen(["sleep", "300"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        outside = self.wd / "states" / "external-log"
        outside.mkdir(parents=True)
        original_pid_file = outside / "job.out.pid"
        original_pid_file.write_text(f"{proc.pid}\n")
        registry = self.wd / sg.STATE_DIRNAME / sg.BACKGROUND_PID_DIRNAME
        registry.mkdir(parents=True)
        (registry / f"{proc.pid}.pid").write_text(f"{proc.pid}\n{original_pid_file}\n")

        allow, reason = sg.decide("spec_validation", self.wd)

        self.assertFalse(allow)
        command = reason.split("`", 2)[1]
        waiter = subprocess.Popen(shlex.split(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert waiter.stdout is not None
            first_line = waiter.stdout.readline()
            self.assertIn(f"waiting on pid {proc.pid}", first_line)
            proc.terminate()
            proc.wait(timeout=5)
            stdout, stderr = waiter.communicate(timeout=5)
        finally:
            if waiter.poll() is None:
                waiter.kill()
                waiter.wait()
        self.assertEqual(waiter.returncode, 0, stderr)
        self.assertIn(f"pid {proc.pid} exited", stdout)

    def test_malformed_managed_registry_blocks_instead_of_hiding_job(self) -> None:
        self.deliver()
        registry = self.wd / sg.STATE_DIRNAME / sg.BACKGROUND_PID_DIRNAME
        registry.mkdir(parents=True)
        (registry / "broken.pid").write_text("not-a-pid\n")

        allow, reason = sg.decide("spec_validation", self.wd)

        self.assertFalse(allow)
        self.assertIn("cannot prove", reason)

    def test_target_level_scan_finds_nested_worker_registry(self) -> None:
        self.deliver()
        proc = self.spawn_sleeper(self.wd / "states" / "worker-job.pid")
        registry = self.wd / "confirmation" / "MC-1" / sg.STATE_DIRNAME / sg.BACKGROUND_PID_DIRNAME
        registry.mkdir(parents=True)
        (registry / f"{proc.pid}.pid").write_text(f"{proc.pid}\n")

        allow, reason = sg.decide("spec_validation", self.wd)

        self.assertFalse(allow)
        self.assertIn(f"{proc.pid}.pid", reason)


class TestHookEntry(GateCase):
    """The claude/codex subcommands, driven exactly as the CLIs drive them:
    by file path, hook JSON on stdin, decision JSON on stdout."""

    def test_claude_block_wire_contract(self) -> None:
        rc, out = self.run_hook("claude")
        self.assertEqual(rc, 0)
        decision = json.loads(out)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("bug-report.md", decision["reason"])

    def test_codex_block_wire_contract(self) -> None:
        rc, out = self.run_hook("codex")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["decision"], "block")

    def test_allow_is_silent(self) -> None:
        self.deliver()
        rc, out = self.run_hook("claude")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_block_increments_counter_and_logs(self) -> None:
        self.run_hook("claude")
        self.run_hook("claude")
        self.assertEqual(sg._read_blocks(self.wd), 2)
        log = (self.wd / sg.STATE_DIRNAME / "gate.log").read_text()
        self.assertEqual(log.count("block"), 2)

    def test_parallel_worker_scope_ignores_sibling_pid_and_isolates_fuse(self) -> None:
        scope_a = self.wd / "confirmation" / "MC-1"
        scope_b = self.wd / "confirmation" / "MC-2"
        scope_a.mkdir(parents=True)
        scope_b.mkdir(parents=True)
        self.spawn_sleeper(scope_b / "worktree" / "job.out.pid")

        rc_a, out_a = self.run_hook("claude", "bug_confirmation_turn", scope_a)
        rc_b, out_b = self.run_hook("claude", "bug_confirmation_turn", scope_b)

        self.assertEqual((rc_a, out_a), (0, ""))
        self.assertEqual(rc_b, 0)
        self.assertIn("job.out.pid", json.loads(out_b)["reason"])
        self.assertEqual(sg._read_blocks(scope_a), 0)
        self.assertEqual(sg._read_blocks(scope_b), 1)

    def test_unwritable_state_fails_open(self) -> None:
        os.chmod(self.wd, 0o500)
        self.addCleanup(os.chmod, self.wd, 0o700)
        rc, out = self.run_hook("claude")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_garbage_stdin_fails_open_on_no_context(self) -> None:
        r = subprocess.run(
            [sys.executable, str(GATE), "claude"],
            input="not json",
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("SPECULAR_")},
        )
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")

    def test_decide_exception_fails_open(self) -> None:
        # the load-bearing guarantee: a crash inside decide() must allow the
        # stop (exit 0, no block), never wedge a healthy run
        env = os.environ.copy()
        env["SPECULAR_PHASE"] = "spec_validation"
        env["SPECULAR_WORK_DIR"] = str(self.wd)
        with mock.patch.object(sg, "decide", side_effect=RuntimeError("boom")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                old = sys.stdin
                sys.stdin = io.StringIO(json.dumps({"hook_event_name": "Stop"}))
                try:
                    rc = sg.main(["claude"])
                finally:
                    sys.stdin = old
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), "")


class TestAgyHook(GateCase):
    """The agy subcommand: camelCase input, {"decision": "continue"} to keep
    the agent going, {} to let it stop (agy parses hook output strictly)."""

    def agy_payload(self, reason: str | None = "NO_TOOL_CALL", **extra: object) -> dict[str, object]:
        # The shape agy 1.5.27 sends (recorded from a real run).
        payload: dict[str, object] = {
            "conversationId": "c-1",
            "rootConversationId": "c-1",
            "workspacePaths": [str(self.wd)],
            "transcriptPath": str(self.wd / "no-transcript.jsonl"),
            "hookEventName": "Stop",
            "cwd": str(self.wd),
            "executionNum": 0,
            "error": "",
            "fullyIdle": True,
            "continuationActive": False,
        }
        if reason is not None:
            payload["terminationReason"] = reason
        payload.update(extra)
        return payload

    def transcript(self, *responses: str, extra_lines: tuple[str, ...] = ()) -> str:
        path = self.wd / "transcript_full.jsonl"
        lines = [json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"})]
        for i, text in enumerate(responses, 1):
            lines.append(json.dumps({"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": text}))
        path.write_text("\n".join([*lines, *extra_lines]) + "\n")
        return str(path)

    def test_agy_continue_wire_contract(self) -> None:
        rc, out = self.run_hook("agy", payload=self.agy_payload())
        self.assertEqual(rc, 0)
        self.assertEqual(set(json.loads(out)), {"decision", "reason"})
        self.assertEqual(json.loads(out)["decision"], "continue")
        self.assertIn("bug-report.md", json.loads(out)["reason"])
        self.assertEqual(sg._read_blocks(self.wd), 1)
        log = (self.wd / sg.STATE_DIRNAME / "gate.log").read_text()
        self.assertIn("agy phase=spec_validation block (continuationActive=False)", log)

    def test_agy_allow_prints_an_empty_object(self) -> None:
        self.deliver()
        rc, out = self.run_hook("agy", payload=self.agy_payload())
        self.assertEqual((rc, out), (0, "{}\n"))
        self.assertEqual(sg._read_blocks(self.wd), 0)

    def test_agy_lets_stops_it_did_not_choose_through(self) -> None:
        for reason in sorted(sg.AGY_FORCED_STOPS):
            with self.subTest(reason=reason):
                rc, out = self.run_hook("agy", payload=self.agy_payload(reason, error="Error 429"))
                self.assertEqual((rc, out), (0, "{}\n"))
                self.assertEqual(sg._read_blocks(self.wd), 0)
                log = (self.wd / sg.STATE_DIRNAME / "gate.log").read_text().splitlines()[-1]
                self.assertIn(f"allow (continuationActive=False) agy ended the turn itself ({reason})", log)

    def test_agy_lets_subagent_stops_through(self) -> None:
        rc, out = self.run_hook("agy", payload=self.agy_payload(conversationId="sub-2"))
        self.assertEqual((rc, out), (0, "{}\n"))
        self.assertEqual(sg._read_blocks(self.wd), 0)
        log = (self.wd / sg.STATE_DIRNAME / "gate.log").read_text()
        self.assertIn("allow (continuationActive=False) a subagent stopped", log)

    def test_agy_lets_stops_with_its_own_background_work_through(self) -> None:
        # agy resumes the agent when its own work finishes; the gate checks that later stop.
        self.spawn_sleeper(self.wd / "tlc" / "run.pid")
        rc, out = self.run_hook("agy", payload=self.agy_payload(fullyIdle=False))
        self.assertEqual((rc, out), (0, "{}\n"))
        self.assertEqual(sg._read_blocks(self.wd), 0)
        rc, out = self.run_hook("agy", payload=self.agy_payload(fullyIdle=True))
        self.assertIn("run.pid", json.loads(out)["reason"])

    def test_agy_gates_every_other_stop(self) -> None:
        # Without the fields that mark a subagent or agy's own background work.
        bare = self.agy_payload()
        for key in ("conversationId", "rootConversationId", "fullyIdle"):
            del bare[key]
        payloads: list[tuple[str, dict[str, object]]] = [
            *(
                (f"terminationReason={r}", self.agy_payload(r))
                for r in ("NO_TOOL_CALL", "TERMINAL_STEP_TYPE", "NEW", None)
            ),
            ("no ids or fullyIdle", bare),
            *((f"fullyIdle={v!r}", self.agy_payload(fullyIdle=v)) for v in (None, 0, "false")),
        ]
        for name, payload in payloads:
            with self.subTest(name):
                sg.reset_state(self.wd)  # keep the fuse closed
                out = self.run_hook("agy", payload=payload)[1]
                self.assertEqual(json.loads(out)["decision"], "continue")

    def test_agy_continuation_is_logged_and_still_counts_toward_the_fuse(self) -> None:
        os.environ["SPECULAR_STOP_GATE_CAP"] = "2"
        outs = [self.run_hook("agy", payload=self.agy_payload(continuationActive=i > 0))[1] for i in range(3)]
        self.assertEqual([json.loads(o)["decision"] for o in outs[:2]], ["continue", "continue"])
        self.assertEqual(outs[2], "{}\n")  # fuse open: the stop goes through
        self.assertTrue((self.wd / sg.STATE_DIRNAME / "FAILED-HOOK-CAP").is_file())
        log = (self.wd / sg.STATE_DIRNAME / "gate.log").read_text()
        self.assertIn("block (continuationActive=True)", log)

    def test_agy_live_background_job_blocks(self) -> None:
        self.deliver()
        self.spawn_sleeper(self.wd / "tlc" / "run.pid")
        rc, out = self.run_hook("agy", payload=self.agy_payload())
        self.assertEqual(json.loads(out)["decision"], "continue")
        self.assertIn("run.pid", json.loads(out)["reason"])

    def test_agy_malformed_input_fails_open(self) -> None:
        for raw in ("not json", "[]", ""):
            with self.subTest(raw=raw):
                r = subprocess.run(
                    [sys.executable, str(GATE), "agy"],
                    input=raw,
                    capture_output=True,
                    text=True,
                    env={k: v for k, v in os.environ.items() if not k.startswith("SPECULAR_")},
                )
                self.assertEqual((r.returncode, r.stdout), (0, "{}\n"))

    def test_agy_last_message_comes_from_the_transcript(self) -> None:
        request = self.wd / "request.json"
        request.write_text(json.dumps({"token": "tok", "handoff_path": "h.md"}))
        env = {"SPECULAR_CONTEXT_REQUEST": str(request), "SPECULAR_CONTEXT_TOKEN": "tok"}

        def decision(path: str) -> str:
            out = self.run_hook("agy", "main", payload=self.agy_payload(transcriptPath=path), extra_env=env)[1]
            return str(json.loads(out).get("decision", "stop"))

        # The yield is a pause, not the end of the phase.
        self.assertEqual(decision(self.transcript("Saving.", "Saved.\nSPECULAR_CONTEXT_YIELD tok")), "stop")
        # A turn that kept working past its request meets the contract.
        self.assertEqual(decision(self.transcript("SPECULAR_CONTEXT_YIELD tok", "Kept working; all done.")), "continue")
        self.assertEqual(decision(self.transcript("SPECULAR_CONTEXT_YIELD other")), "continue")
        # Other steps after the last response do not hide it.
        later = json.dumps({"step_index": 9, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "note"})
        self.assertEqual(decision(self.transcript("SPECULAR_CONTEXT_YIELD tok", extra_lines=(later,))), "stop")
        # Without a readable transcript the gate knows no message, and a pending
        # request counts as the pause, as for a Claude hook input without one.
        self.assertEqual(decision(str(self.wd / "missing.jsonl")), "stop")
        self.assertEqual(decision(self.transcript("x", extra_lines=('{"type": "PLANNER_RESPONSE", broken',))), "stop")
        request.unlink()
        self.assertEqual(decision(self.transcript("SPECULAR_CONTEXT_YIELD tok")), "continue")

    def test_agy_last_message_helper(self) -> None:
        self.assertIsNone(sg._agy_last_message({}))
        self.assertIsNone(sg._agy_last_message({"transcriptPath": 3}))
        self.assertIsNone(sg._agy_last_message({"transcriptPath": str(self.wd)}))  # a directory
        self.assertIsNone(sg._agy_last_message({"transcriptPath": self.transcript()}))
        self.assertEqual(sg._agy_last_message({"transcriptPath": self.transcript("a", "b\nc")}), "b\nc")
        bad = json.dumps({"type": "PLANNER_RESPONSE", "content": None})
        self.assertIsNone(sg._agy_last_message({"transcriptPath": self.transcript("a", extra_lines=(bad,))}))


class TestAcceptEntry(GateCase):
    def accept(self, phase: str) -> tuple[int, str]:
        r = subprocess.run(
            [sys.executable, str(GATE), "accept", phase, str(self.wd)],
            capture_output=True,
            text=True,
        )
        return r.returncode, r.stdout.strip()

    def test_ok_silent(self) -> None:
        self.deliver()
        rc, out = self.accept("spec_validation")
        self.assertEqual((rc, out), (0, ""))

    def test_deliverable_cannot_hide_nested_registered_worker(self) -> None:
        self.deliver()
        proc = self.spawn_sleeper(self.wd / "states" / "worker-job.pid")
        registry = self.wd / "confirmation" / "MC-1" / sg.STATE_DIRNAME / sg.BACKGROUND_PID_DIRNAME
        registry.mkdir(parents=True)
        (registry / f"{proc.pid}.pid").write_text(f"{proc.pid}\n")

        rc, out = self.accept("spec_validation")

        self.assertEqual(rc, 1)
        self.assertIn(f"{proc.pid}.pid", out)

    def test_missing_deliverable_exit_1(self) -> None:
        rc, out = self.accept("spec_validation")
        self.assertEqual(rc, 1)
        self.assertIn("bug-report.md", out)

    def test_missing_with_fuse_marker_mentions_it(self) -> None:
        (self.wd / sg.STATE_DIRNAME).mkdir()
        (self.wd / sg.STATE_DIRNAME / "FAILED-HOOK-CAP").write_text("x\n")
        rc, out = self.accept("spec_validation")
        self.assertEqual(rc, 1)
        self.assertIn("fuse", out)

    def test_blocked_exit_3(self) -> None:
        (self.wd / "spec" / "BLOCKED.md").write_text("cannot build\n")
        rc, out = self.accept("spec_validation")
        self.assertEqual(rc, 3)
        self.assertIn("BLOCKED.md", out)

    def test_blocked_reports_orphans(self) -> None:
        (self.wd / "spec" / "BLOCKED.md").write_text("stuck\n")
        self.spawn_sleeper(self.wd / "spec" / "output" / "job.out.pid")
        rc, out = self.accept("spec_validation")
        self.assertEqual(rc, 3)
        self.assertIn("job.out.pid", out)

    def test_blocked_surfaces_even_without_contract(self) -> None:
        (self.wd / "spec" / "BLOCKED.md").write_text("cannot build\n")
        rc, _ = self.accept("harness_generation")
        self.assertEqual(rc, 3)

    def test_no_contract_silent_ok(self) -> None:
        rc, out = self.accept("code_analysis")
        self.assertEqual((rc, out), (0, ""))

    def test_deliverable_wins_over_stale_blocked(self) -> None:
        self.deliver()
        (self.wd / "spec" / "BLOCKED.md").write_text("was stuck earlier\n")
        rc, _ = self.accept("spec_validation")
        self.assertEqual(rc, 0)


class TestUsage(unittest.TestCase):
    def test_bad_argv_exit_2(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = sg.main(["bogus"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
