"""Real event-to-CLI wiring with fixture Agent calls; no LLM or TLC execution."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import test_cli_pipeline as base_fixtures
import test_incremental_ci as incremental_fixtures
import yaml

from specular import jars, resumelib, update_workflow
from specular.ci_store import CIStore
from specular.phaselib import _MANUAL_SESSION_RESUME_PROMPT

# Agent reports for the fixture update workflow.
REPRODUCED = json.dumps(
    {
        "bugs": [
            {
                "key": "lease.renew:stale",
                "title": "A retry gets a stale lease",
                "origin": "INTRODUCED",
                "detail": "lease.py:9: renew(2) returned the expired lease.",
                "test": {"name": "renew(2)", "old": "pass", "new": "reproduced"},
            }
        ]
    }
)
FIXED = json.dumps({"bugs": [], "fixed": {"lease.renew:stale": {"name": "renew(2)", "new": "pass"}}})


class GitHubEvents(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = incremental_fixtures.IncrementalCLI()
        self.fixture.setUp()
        self.addCleanup(self.fixture.helper.doCleanups)
        self.root = self.fixture.root
        self.ci = self.fixture.ci
        self.source = self.fixture.source
        self.fixture.git("branch", "-M", "trunk")
        self.write_config("trigger:\n  mode: auto\n")
        self.fixture.initialize()

    def calls(self) -> int:
        return Path(str(self.fixture.adapter) + ".phases").read_text().splitlines().count("incremental")

    def event(
        self,
        name: str,
        payload: dict[str, Any],
        *options: str,
        model: str | None = "fixture-model",
        extra_env: dict[str, str] | None = None,
        signal_on: Path | None = None,
        crash: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        request = self.fixture.work / f"event-{secrets.token_hex(4)}.json"
        request.write_text(json.dumps({"repository": {"full_name": "example/project"}, **payload}))
        reports = self.fixture.work / f"reports-{secrets.token_hex(4)}"
        environment = {
            key: value
            for key, value in os.environ.items()
            if key not in base_fixtures._VOLATILE
            and key
            not in {
                "SPECULAR_CI_RECEIPT",
                "SPECULAR_CI_BORROW_LEASE",
                "SPECULAR_CI_EVENT_LOCK_FD",
                "SPECULAR_CI_LOCK_FD",
                "SPECULAR_WORKFLOW_RUN",
                "GITHUB_RUN_ATTEMPT",
                "TLA2TOOLS",
                "TLC_COMMUNITY_MODULES",
            }
        }
        environment.update(
            {
                "GITHUB_REPOSITORY": "example/project",
                "GITHUB_EVENT_NAME": name,
                "GITHUB_EVENT_PATH": str(request),
                "GITHUB_REF": "refs/heads/trunk",
                "GITHUB_SHA": self.fixture.git("rev-parse", "HEAD"),
                "HOME": str(self.fixture.work),
                **(extra_env or {}),
            }
        )
        tuning = ["--agent=fake", f"--model={model}", "--effort=high"] if model is not None else []
        command = [
            sys.executable,
            str(self.root / "src/specular/cli.py"),
            "ci",
            f"--ci-dir={self.ci}",
            f"--artifact={self.source}",
            f"--reports-dir={reports}",
            *tuning,
            *options,
        ]
        if signal_on is None:
            result = subprocess.run(
                command, env=environment, cwd=self.fixture.work, capture_output=True, text=True, timeout=90
            )
        else:
            with subprocess.Popen(
                command,
                env=environment,
                cwd=self.fixture.work,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as process:
                try:
                    deadline = time.monotonic() + 30
                    while not signal_on.exists() and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(signal_on.exists(), "the fixture Agent did not reach the interruption point")
                    if crash:
                        # As if the machine went down: no process can write a result.
                        workflow = signal_on.read_text()
                        pipeline = subprocess.check_output(["ps", "-o", "ppid=", "-p", workflow], text=True)
                        for pid in (process.pid, int(pipeline), int(workflow)):
                            os.kill(pid, signal.SIGKILL)
                    else:
                        process.send_signal(signal.SIGTERM)
                    stdout, stderr = process.communicate(timeout=30)
                    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.communicate(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.communicate()
        return result, reports

    def push(self, target: str | None = None, **kwargs: Any) -> tuple[subprocess.CompletedProcess[str], Path]:
        return self.event(
            "push", {"ref": "refs/heads/trunk", "after": target or self.fixture.git("rev-parse", "HEAD")}, **kwargs
        )

    def write_config(self, text: str) -> None:
        (self.source / ".specular").mkdir(exist_ok=True)
        (self.source / ".specular/ci.yml").write_text(text)
        self.fixture.commit("CI configuration")

    def open_pr(
        self,
        *options: str,
        head: str | None = None,
        draft: bool = False,
        action: str = "synchronize",
        number: int = 7,
        **kwargs: Any,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        head = head or self.fixture.git("rev-parse", "feature")
        return self.event(
            "pull_request_target",
            {
                "number": number,
                "action": action,
                "pull_request": {
                    "draft": draft,
                    "head": {"ref": "feature", "sha": head, "repo": {"full_name": "example/project"}},
                    "base": {"ref": "trunk", "sha": self.fixture.git("rev-parse", "trunk")},
                },
            },
            *options,
            **kwargs,
        )

    def prepare_pr(self) -> None:
        self.fixture.git("checkout", "-qb", "feature")
        self.fixture.change_source("PR change\n")
        self.fixture.git("checkout", "-q", "trunk")

    def squash(self) -> str:
        self.fixture.git("merge", "--squash", "feature")
        self.fixture.git("commit", "-qm", "Squashed feature")
        return self.fixture.git("rev-parse", "HEAD")

    def test_pr_result_is_inherited_after_squash_without_another_agent(self) -> None:
        self.prepare_pr()
        previous = (self.ci / "current").resolve()
        checked, pr_reports = self.open_pr()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual((self.ci / "current").resolve(), previous)
        self.assertRegex(
            (pr_reports / "summary.md").read_text(), r"\| candidate checked \| PASS \| [^|]+ \| \d+s, \$0\.01 \|"
        )
        merged = self.squash()
        pushed, reports = self.push()
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], merged)
        # The inherited row launched no Agent, so it does not repeat the PR check's cost.
        self.assertRegex((reports / "summary.md").read_text(), r"\| inherited PR result \| PASS \| [^|]+ \| - \|")
        self.assertTrue(list(reports.glob("*/summary.md")))
        self.assertFalse(list(reports.rglob("*.resume.json")))

    def test_changed_merge_content_requires_new_checks(self) -> None:
        self.prepare_pr()
        checked, _ = self.open_pr()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        (self.source / "another-module.txt").write_text("new context\n")
        self.fixture.commit("other mainline update")
        self.squash()
        pushed, reports = self.push()
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertEqual(self.calls(), 2)
        self.assertNotIn("inherited PR result", (reports / "summary.md").read_text())

    def test_changed_configuration_does_not_reuse_pr_result(self) -> None:
        self.prepare_pr()
        checked, _ = self.open_pr()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.squash()
        pushed, _ = self.push(model="different-model")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertEqual(self.calls(), 2)

    def _agy_fixture_path(self) -> str:
        # Reuse the deterministic phase fixture, not a live Antigravity account.
        adapter = self.fixture.adapter.with_name("agy.sh")
        adapter.write_text(f'#!/bin/sh\nexec "$(dirname "$0")/{self.fixture.adapter.name}" "$@"\n')
        adapter.chmod(0o755)
        skill = self.root / "skills/incremental-modeling/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: incremental-modeling\ndescription: Fixture skill.\n---\n")
        bindir = self.fixture.work / "stub-agy"
        bindir.mkdir()
        agy = bindir / "agy"
        agy.write_text("#!/bin/sh\nexit 1\n")  # No quota report is available.
        agy.chmod(0o755)
        return f"{bindir}{os.pathsep}{os.environ.get('PATH', os.defpath)}"

    def test_changed_agy_project_does_not_reuse_pr_result(self) -> None:
        self.prepare_pr()
        path = self._agy_fixture_path()
        options = ("--agent=agy", "--model=fixture-model")
        checked, _ = self.open_pr(
            *options, "--agy-project=team-a", model=None, extra_env={"PATH": path, "AGY_PROJECT": "ignored"}
        )
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(self.calls(), 1)
        args = Path(f"{self.fixture.adapter}.incremental.args")
        self.assertIn("--agy-project=team-a", args.read_text().splitlines())

        same, reports = self.open_pr(*options, model=None, extra_env={"PATH": path, "AGY_PROJECT": "team-a"})
        self.assertEqual(same.returncode, 0, same.stdout + same.stderr)
        self.assertIn("reused candidate result", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 1)

        different, reports = self.open_pr(
            *options, "--agy-project=team-b", model=None, extra_env={"PATH": path, "AGY_PROJECT": "ignored"}
        )
        self.assertEqual(different.returncode, 0, different.stdout + different.stderr)
        self.assertIn("candidate checked", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 2)
        self.assertIn("--agy-project=team-b", args.read_text().splitlines())

        self.squash()
        inherited, reports = self.event(
            "push",
            {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")},
            *options,
            model=None,
            extra_env={"PATH": path, "AGY_PROJECT": "team-b"},
        )
        self.assertEqual(inherited.returncode, 0, inherited.stdout + inherited.stderr)
        self.assertIn("inherited PR result", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 2)

    def test_agy_resume_preserves_default_and_does_not_cache_unknown_legacy_project(self) -> None:
        self.prepare_pr()
        path = self._agy_fixture_path()
        fail = Path(f"{self.fixture.adapter}.fail")
        options = ("--agent=agy", "--model=fixture-model")
        args = Path(f"{self.fixture.adapter}.incremental.args")
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    self.fixture.git("checkout", "-q", "feature")
                    self.fixture.change_source("Separate update for the legacy resume\n")
                    self.fixture.git("checkout", "-q", "trunk")
                fail.touch()
                try:
                    failed, reports = self.open_pr(
                        *options,
                        "--agy-project=old-project" if legacy else "--agy-project=",
                        model=None,
                        extra_env={"PATH": path, "AGY_PROJECT": "team-a"},
                    )
                finally:
                    fail.unlink()
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("**Resume run ID**", (reports / "summary.md").read_text())
                run = self.fixture.latest()
                saved = resumelib.load_configuration(run)
                if legacy:
                    saved.pop("agy_project")
                    resumelib.save_configuration(run, saved)
                else:
                    self.assertEqual(saved.get("agy_project"), "")

                resumed, _ = self.event(
                    "workflow_dispatch",
                    {},
                    f"--resume-run-id={run.name}",
                    model=None,
                    extra_env={"PATH": path, "AGY_PROJECT": "team-b"},
                )
                self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
                result = json.loads((run / "ci-result.json").read_text())
                snapshot = CIStore(self.ci).snapshot(result["snapshot"])
                if legacy:
                    self.assertIn("--agy-project=team-b", args.read_text().splitlines())
                    self.assertIsNone(snapshot["check_key"])
                else:
                    self.assertIn("--agy-project=", args.read_text().splitlines())
                    self.assertIsNotNone(snapshot["check_key"])

    def test_multi_commit_rebase_merge_inherits_the_final_pr_model(self) -> None:
        base = self.fixture.git("rev-parse", "trunk")
        self.fixture.git("checkout", "-qb", "feature")
        self.fixture.change_source("first PR commit\n")
        first = self.fixture.git("rev-parse", "HEAD")
        self.fixture.change_source("second PR commit\n")
        second = self.fixture.git("rev-parse", "HEAD")
        self.fixture.git("checkout", "-q", "trunk")
        result, _ = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rebased_first = self.fixture.git("commit-tree", f"{first}^{{tree}}", "-p", base, "-m", "rebased first")
        rebased_second = self.fixture.git(
            "commit-tree", f"{second}^{{tree}}", "-p", rebased_first, "-m", "rebased second"
        )
        self.fixture.git("update-ref", "refs/heads/trunk", rebased_second)
        self.fixture.git("checkout", "-q", "--detach", rebased_second)
        result, reports = self.event("push", {"ref": "refs/heads/trunk", "before": base, "after": rebased_second})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], rebased_second)
        self.assertIn("inherited PR result", (reports / "summary.md").read_text())

    def test_duplicate_pr_event_reuses_the_same_checked_tree(self) -> None:
        self.prepare_pr()
        for _ in range(2):
            result, _ = self.open_pr()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)

    def test_merge_queue_reuses_a_matching_pr_candidate(self) -> None:
        self.prepare_pr()
        result, _ = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        base = self.fixture.git("rev-parse", "trunk")
        head = self.fixture.git("rev-parse", "feature")
        group = self.fixture.git("commit-tree", f"{head}^{{tree}}", "-p", base, "-p", head, "-m", "merge group")
        self.fixture.git("update-ref", "refs/heads/queue", group)
        result, reports = self.event(
            "merge_group",
            {"action": "checks_requested", "merge_group": {"base_ref": "refs/heads/trunk", "head_sha": group}},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertIn("reused candidate result", (reports / "summary.md").read_text())

    def test_pr_check_restores_the_canonical_branch_checkout(self) -> None:
        self.prepare_pr()
        result, _ = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        source = self.ci / ".github-ci/source"
        actual = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(actual, self.fixture.git("rev-parse", "trunk"))

    def test_push_checks_cumulative_diff_and_old_events_do_not_regress(self) -> None:
        self.fixture.change_source("B\n")
        earlier = self.fixture.git("rev-parse", "HEAD")
        (self.source / "another-module.txt").write_text("C addition\n")
        self.fixture.change_source("C\n")
        latest = self.fixture.git("rev-parse", "HEAD")
        result, _ = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        diff = (self.fixture.latest() / "source.diff").read_text()
        self.assertIn("-initial\n+C", diff)
        self.assertIn("+C addition", diff)
        for target in (latest, earlier):
            result, reports = self.push(target)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cumulative update", (reports / "summary.md").read_text())
        self.assertIn("no separate check for this event", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], latest)
        result, _ = self.event("workflow_dispatch", {}, f"--revision={earlier}", "--force")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot move it backward", result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], latest)

    def test_schedule_includes_intermediate_changes_before_their_push_event(self) -> None:
        self.fixture.change_source("B change\n")
        earlier = self.fixture.git("rev-parse", "HEAD")
        (self.source / "another-module.txt").write_text("C addition\n")
        self.fixture.commit("C")
        latest = self.fixture.git("rev-parse", "HEAD")
        result, _ = self.event("schedule", {})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        diff = (self.fixture.latest() / "source.diff").read_text()
        self.assertIn("-initial\n+B change", diff)
        self.assertIn("+C addition", diff)
        result, reports = self.push(earlier)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cumulative update", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], latest)

    def test_clean_pr_cannot_reuse_a_dirty_initialization(self) -> None:
        self.ci = self.fixture.ci = self.fixture.work / "dirty-ci"
        (self.source / "logic.txt").write_text("uncommitted initialization\n")
        result = self.fixture.run_ci(
            "--ci-init",
            "--agent=fake",
            "--model=fixture-model",
            "--effort=high",
            f"--artifact={self.source}",
            "footest",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(CIStore(self.ci).current()["dirty"])
        (self.source / "logic.txt").write_text("initial\n")
        self.fixture.git("checkout", "-qb", "feature")
        self.fixture.git("commit", "--allow-empty", "-qm", "same committed tree")
        self.fixture.git("checkout", "-q", "trunk")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertNotIn("reused current result", (reports / "summary.md").read_text())
        self.assertIn("-uncommitted initialization\n+initial", (self.fixture.latest() / "source.diff").read_text())
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("reused candidate result", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 1)

    def check_manual_resume(self, *, candidate: bool) -> None:
        if candidate:
            self.prepare_pr()
        else:
            self.fixture.change_source("B\n")
        event = self.open_pr if candidate else self.push
        original = (self.ci / "current").resolve()
        fail = Path(str(self.fixture.adapter) + ".fail")
        fail.touch()
        result, _ = event()
        self.assertNotEqual(result.returncode, 0)
        run = self.fixture.latest()
        self.assertEqual((self.ci / "current").resolve(), original)
        fail.unlink()
        result = self.fixture.run_ci(f"--run-id={run.name}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        resumed = (self.ci / "current").resolve()
        self.assertEqual(resumed == original, candidate)
        result, reports = event()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 2)  # Failed call + native resume; event adds no Agent call.
        self.assertEqual((self.ci / "current").resolve(), resumed)
        self.assertIn("reused", (reports / "summary.md").read_text())
        attempts = list((self.ci / ".github-ci/attempts").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        attempt = json.loads(attempts[0].read_text())
        self.assertTrue(attempt["complete"])
        self.assertEqual(attempt["run_id"], run.name)

    def test_branch_manual_resume_reconciles_failed_attempt(self) -> None:
        self.check_manual_resume(candidate=False)

    def test_pr_manual_resume_reconciles_failed_attempt(self) -> None:
        self.check_manual_resume(candidate=True)

    def fail_github_check(self, *, candidate: bool = False) -> Path:
        if candidate:
            self.prepare_pr()
        else:
            self.fixture.change_source("first update\n")
        fail = Path(f"{self.fixture.adapter}.fail")
        fail.touch()
        try:
            result, reports = self.open_pr() if candidate else self.push()
        finally:
            fail.unlink()
        self.assertNotEqual(result.returncode, 0)
        run = self.fixture.latest()
        self.assertIn("**Resume run ID**", (reports / "summary.md").read_text())
        self.assertTrue(json.loads((run / "ci-result.json").read_text())["resume"])
        return run

    def dispatch_resume(self, run_id: str, *options: str) -> tuple[subprocess.CompletedProcess[str], Path]:
        return self.event(
            "workflow_dispatch",
            {},
            f"--resume-run-id={run_id}",
            *options,
            model=None,
            extra_env={"SPECULAR_MODEL": "new-model", "SPECULAR_EFFORT": "low"},
        )

    def assert_resume_result(self, run: Path, reports: Path, commit: str, *, candidate: bool) -> None:
        result = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual((result["run_id"], result["complete"], result["candidate"]), (run.name, True, candidate))
        publication = CIStore(self.ci).snapshot(result["snapshot"])
        self.assertEqual(publication["source_commit"], commit)
        self.assertIn(f"| {commit} | resumed | PASS | {run.name} |", (reports / "summary.md").read_text())
        self.assertTrue((reports / run.name / "ci-report.md").is_file())
        args = Path(f"{self.fixture.adapter}.incremental.args").read_text().splitlines()
        self.assertIn("--model=fixture-model", args)
        self.assertIn("--effort=high", args)
        prompt = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--prompt-file="))
        self.assertIn(_MANUAL_SESSION_RESUME_PROMPT, Path(prompt).read_text())
        self.assertEqual(Path(f"{self.fixture.adapter}.resumed").read_text(), "fixture-native-session\n")

    def test_dispatch_resumes_saved_branch_revision_and_configuration(self) -> None:
        run = self.fail_github_check()
        commit = self.fixture.git("rev-parse", "HEAD")
        runs = sorted((self.ci / "runs").iterdir())
        self.fixture.change_source("newer commit at dispatch time\n")
        result, reports = self.dispatch_resume(run.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_resume_result(run, reports, commit, candidate=False)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], commit)
        self.assertEqual(sorted((self.ci / "runs").iterdir()), runs)
        self.assertEqual(self.calls(), 2)

    def test_dispatch_resumes_pr_checkpoint_without_a_result_or_baseline_change(self) -> None:
        baseline = (self.ci / "current").resolve()
        run = self.fail_github_check(candidate=True)
        commit = json.loads((run / "ci-input.json").read_text())["source_commit"]
        (run / "ci-result.json").unlink()  # The runner can stop before the result is written.
        result, reports = self.dispatch_resume(run.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_resume_result(run, reports, commit, candidate=True)
        self.assertEqual((self.ci / "current").resolve(), baseline)
        reused, replay_reports = self.open_pr()
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("reused candidate result", (replay_reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 2)

    def test_resume_after_checker_upgrade_does_not_cache_mixed_result(self) -> None:
        binary = self.root / "lib/warpspec"
        binary.parent.mkdir(exist_ok=True)
        binary.write_text("#!/bin/sh\necho 'warpspec 0.4.0'\n")
        binary.chmod(0o755)
        self.prepare_pr()

        fail = Path(f"{self.fixture.adapter}.fail")
        fail.touch()
        self.assertNotEqual(self.open_pr("--checker=warpspec")[0].returncode, 0)
        run = self.fixture.latest()
        self.assertEqual(json.loads((run / "run.json").read_text())["checker_version"], "warpspec 0.4.0")
        fail.unlink()
        binary.write_text("#!/bin/sh\necho 'warpspec 0.5.0'\n")
        resumed, _ = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        snapshot = json.loads((run / "ci-result.json").read_text())["snapshot"]
        self.assertIsNone(CIStore(self.ci).snapshot(snapshot)["check_key"])
        self.assertEqual(self.open_pr("--checker=warpspec")[0].returncode, 0)
        self.assertEqual(self.calls(), 3)

    def test_dispatch_resumes_a_signaled_github_check(self) -> None:
        baseline = (self.ci / "current").resolve()
        self.fixture.change_source("update that will be interrupted\n")
        commit = self.fixture.git("rev-parse", "HEAD")
        ready = Path(f"{self.fixture.adapter}.ready")
        self.fixture.adapter.write_text(
            self.fixture.adapter.read_text().replace(
                '    if [ -f "$0.fail" ]; then\n',
                '    if [ -f "$0.fail" ]; then\n      touch "$0.ready"\n      sleep 60\n',
                1,
            )
        )
        fail = Path(f"{self.fixture.adapter}.fail")
        fail.touch()
        stopped, reports = self.push(signal_on=ready)
        self.assertNotEqual(stopped.returncode, 0)
        fail.unlink()
        run = self.fixture.latest()
        result = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual(result["failure"], "interrupted")
        self.assertIn(f"--run-id={run.name}", result["resume"])
        self.assertIn("**Resume run ID**", (reports / "summary.md").read_text())
        self.assertEqual((self.ci / "current").resolve(), baseline)
        resumed, reports = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assert_resume_result(run, reports, commit, candidate=False)
        self.assertEqual(self.calls(), 2)

    def test_signal_before_session_is_saved_does_not_offer_resume(self) -> None:
        baseline = (self.ci / "current").resolve()
        self.fixture.change_source("update interrupted before saving the session\n")
        ready = Path(f"{self.fixture.adapter}.ready")
        pause = Path(f"{self.fixture.adapter}.pause-before-session")
        self.fixture.adapter.write_text(
            self.fixture.adapter.read_text().replace(
                '    if [ ! -f "$resume" ]; then printf "fixture-native-session\\n" > "$resume"; fi\n',
                '    if [ -f "$0.pause-before-session" ]; then touch "$0.ready"; sleep 60; fi\n'
                '    if [ ! -f "$resume" ]; then printf "fixture-native-session\\n" > "$resume"; fi\n',
                1,
            )
        )
        pause.touch()
        try:
            stopped, reports = self.push(signal_on=ready)
        finally:
            pause.unlink()
        self.assertNotEqual(stopped.returncode, 0)
        run = self.fixture.latest()
        (entry,) = resumelib.active_entries(run)
        self.assertFalse(Path(entry["resume_state"]).exists())
        result = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual(result["failure"], "interrupted")
        self.assertIsNone(result["resume"])
        summary = (reports / "summary.md").read_text()
        self.assertNotIn("**Resume run ID**", summary)
        self.assertIn("Start a new check", summary)
        self.assertEqual((self.ci / "current").resolve(), baseline)

        resumed, _ = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 1)
        self.assertIn("has no saved resume command", resumed.stderr)
        self.assertEqual(self.calls(), 1)

        fresh, reports = self.event("workflow_dispatch", {}, "--force")
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertNotEqual(self.fixture.latest(), run)
        self.assertIn("| checked | PASS |", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 2)

    def test_agent_failure_before_session_is_saved_does_not_offer_resume(self) -> None:
        self.fixture.change_source("update whose Agent fails before saving the session\n")
        crash = Path(f"{self.fixture.adapter}.crash-before-session")
        self.fixture.adapter.write_text(
            self.fixture.adapter.read_text().replace(
                '    if [ ! -f "$resume" ]; then printf "fixture-native-session\\n" > "$resume"; fi\n',
                '    if [ -f "$0.crash-before-session" ]; then printf "failed\\n" > "$log"; exit 9; fi\n'
                '    if [ ! -f "$resume" ]; then printf "fixture-native-session\\n" > "$resume"; fi\n',
                1,
            )
        )
        crash.touch()
        try:
            failed, reports = self.push()
        finally:
            crash.unlink()
        self.assertNotEqual(failed.returncode, 0)
        run = self.fixture.latest()
        (entry,) = resumelib.active_entries(run)
        self.assertFalse(Path(entry["resume_state"]).exists())
        result = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual((result["failure"], result["resume"]), ("error", None))
        self.assertIn("No unfinished conversation is available", failed.stdout)
        self.assertNotIn("**Resume run ID**", (reports / "summary.md").read_text())

        resumed, _ = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 1)
        self.assertIn("has no saved resume command", resumed.stderr)

        (run / "ci-result.json").unlink()  # The runner can stop before the result is written.
        resumed, _ = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 1)
        self.assertIn("has no saved resume checkpoint", resumed.stderr)
        self.assertFalse((run / "ci-result.json").exists())
        self.assertEqual(self.calls(), 1)

    def test_dispatch_resume_can_stop_again_without_advancing_baseline(self) -> None:
        run = self.fail_github_check()
        baseline = (self.ci / "current").resolve()
        runs = sorted((self.ci / "runs").iterdir())
        Path(f"{self.fixture.adapter}.fail").touch()
        result, reports = self.dispatch_resume(run.name)
        self.assertNotEqual(result.returncode, 0)
        saved = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual(saved["run_id"], run.name)
        self.assertFalse(saved["complete"])
        self.assertIn(f"--run-id={run.name}", saved["resume"])
        self.assertEqual((self.ci / "current").resolve(), baseline)
        self.assertEqual(sorted((self.ci / "runs").iterdir()), runs)
        self.assertEqual(self.calls(), 2)

    def test_dispatch_rejects_incompatible_resume_requests(self) -> None:
        run = self.fail_github_check()
        baseline = (self.ci / "current").resolve()
        runs = sorted((self.ci / "runs").iterdir())
        for run_id, options, error in (
            ("../outside", (), "valid Specular run ID"),
            ("does-not-exist", (), "no saved inputs"),
            (run.name, ("--branch=unrelated",), "tracks another repository/branch"),
            (run.name, ("--force",), "cannot be combined"),
            (run.name, ("--revision=HEAD",), "cannot be combined"),
            (run.name, ("--model=other",), "cannot be combined"),
        ):
            with self.subTest(run_id=run_id, options=options):
                result, reports = self.dispatch_resume(run_id, *options)
                self.assertEqual(result.returncode, 1)
                self.assertIn(error, (reports / "summary.md").read_text())
        scheduled, _ = self.event("schedule", {}, f"--resume-run-id={run.name}", model=None)
        self.assertEqual(scheduled.returncode, 1)
        self.assertIn("only available for a manual dispatch", scheduled.stderr)
        wrong_repository, _ = self.event(
            "workflow_dispatch",
            {"repository": {"full_name": "another/project"}},
            f"--resume-run-id={run.name}",
            model=None,
            extra_env={"GITHUB_REPOSITORY": "another/project"},
        )
        self.assertEqual(wrong_repository.returncode, 1)
        self.assertIn("tracks another repository/branch", wrong_repository.stderr)
        no_command = run / "ci-result.json"
        no_command.write_text(json.dumps({**json.loads(no_command.read_text()), "resume": None}))
        unresumable, _ = self.dispatch_resume(run.name)
        self.assertEqual(unresumable.returncode, 1)
        self.assertIn("has no saved resume command", unresumable.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual((self.ci / "current").resolve(), baseline)
        self.assertEqual(sorted((self.ci / "runs").iterdir()), runs)

    def test_dispatch_resume_rejects_completed_runs_and_stale_baselines(self) -> None:
        failed_run = self.fail_github_check()
        self.fixture.change_source("new update\n")
        advance, _ = self.push()
        self.assertEqual(advance.returncode, 0, advance.stdout + advance.stderr)
        completed_run = self.fixture.latest()
        for run, error in ((failed_run, "current model advanced"), (completed_run, "already complete")):
            with self.subTest(run=run.name):
                result, _ = self.dispatch_resume(run.name)
                self.assertEqual(result.returncode, 1)
                self.assertIn(error, result.stderr)
        self.assertEqual(self.calls(), 2)

    def test_failed_update_is_included_in_the_next_successful_cumulative_diff(self) -> None:
        self.fixture.change_source("B change\n")
        earlier = self.fixture.git("rev-parse", "HEAD")
        original = (self.ci / "current").resolve()
        fail = Path(str(self.fixture.adapter) + ".fail")
        fail.touch()
        result, _ = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.ci / "current").resolve(), original)
        fail.unlink()
        (self.source / "another-module.txt").write_text("C addition\n")
        self.fixture.commit("C")
        result, _ = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        diff = (self.fixture.latest() / "source.diff").read_text()
        self.assertIn("-initial\n+B change", diff)
        self.assertIn("+C addition", diff)
        latest = (self.ci / "current").resolve()
        result, reports = self.push(earlier)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no separate check for this event", (reports / "summary.md").read_text())
        self.assertEqual((self.ci / "current").resolve(), latest)
        self.assertEqual(self.calls(), 2)

    def test_failed_check_reports_its_failure_category_and_resume_command(self) -> None:
        self.fixture.change_source("B\n")
        self.fixture.interrupt_incremental((75, 9))
        result, reports = self.push()
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        run = self.fixture.latest()
        resume = f"specular run --ci-dir={self.ci} --run-id={run.name}"
        attempts = list((self.ci / ".github-ci/attempts").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        attempt = json.loads(attempts[0].read_text())
        self.assertEqual(
            {key: attempt[key] for key in ("status", "complete", "exit_code", "failure", "reason", "resume")},
            {
                "status": "incomplete",
                "complete": False,
                "exit_code": 75,
                "failure": "provider",
                "reason": "rate_limit",
                "resume": resume,
            },
        )
        summary = (reports / "summary.md").read_text()
        self.assertIn("| incomplete (provider: rate_limit) | - |", summary)
        # The rate-limited Agent reported no token usage, so only its runtime is known.
        self.assertRegex(
            summary, rf"\| incomplete \(provider: rate_limit\) \| - \| {run.name} \| \d+s \(incomplete\) \|"
        )
        self.assertIn(f"<code>{resume}</code>", summary)
        exported = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual((exported["complete"], exported["failure"]), (False, "provider"))
        self.assertIs(exported["usage"]["complete"], False)
        self.assertGreater(exported["usage"]["runtime_seconds"], 0)
        self.assertIsNone(exported["usage"]["cost_usd"])

        result, reports = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), 1)
        summary = (reports / "summary.md").read_text()
        self.assertIn("already attempted (incomplete) (provider: rate_limit)", summary)
        self.assertRegex(
            summary, rf"\| already attempted \(incomplete\) \(provider: rate_limit\) \| - \| {run.name} \| - \|"
        )
        self.assertIn(f"<code>{resume}</code>", summary)

        # A manual resume on the runner changes the outcome without a new attempt record.
        resumed = self.fixture.run_ci(f"--run-id={run.name}")
        self.assertEqual(resumed.returncode, 9, resumed.stdout + resumed.stderr)
        result, reports = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), 2)
        summary = (reports / "summary.md").read_text()
        self.assertIn("already attempted (incomplete) |", summary)
        self.assertNotIn("rate_limit", summary)
        self.assertIn(f"<code>{resume}</code>", summary)

    def test_completed_check_exports_its_result_record(self) -> None:
        self.fixture.change_source("B\n")
        result, reports = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run = self.fixture.latest()
        exported = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual((exported["complete"], exported["verdict"]), (True, "PASS"))
        self.assertEqual(
            {key: exported["usage"][key] for key in ("complete", "total_tokens", "cached_input_tokens", "cost_usd")},
            {"complete": True, "total_tokens": 150, "cached_input_tokens": 50, "cost_usd": 0.01},
        )
        summary = (reports / "summary.md").read_text()
        self.assertRegex(summary, rf"\| checked \| PASS \| {run.name} \| \d+s, \$0\.01 \|")
        self.assertNotIn("Resume an unfinished check", summary)

    def test_failure_is_not_retried_by_schedule_but_manual_force_can_rerun(self) -> None:
        self.fixture.change_source("B\n")
        previous = (self.ci / "current").resolve()
        fail = Path(str(self.fixture.adapter) + ".fail")
        fail.touch()
        result, _ = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.ci / "current").resolve(), previous)
        # A stray completion file is not a successfully published result.
        (self.fixture.latest() / "ci-result.json").write_text(
            json.dumps({"complete": True, "candidate": False, "snapshot": previous.relative_to(self.ci).as_posix()})
        )
        fail.unlink()
        for name, payload in (
            ("push", {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")}),
            ("schedule", {}),
        ):
            result, _ = self.event(name, payload)
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), 1)
        result, _ = self.event("workflow_dispatch", {}, "--force")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 2)

    def test_external_fork_is_skipped_without_running_or_changing_ci_state(self) -> None:
        before = set(self.ci.iterdir())
        result, reports = self.event(
            "pull_request_target",
            {
                "number": 9,
                "action": "opened",
                "pull_request": {
                    "head": {"sha": "a" * 40, "repo": {"full_name": "external/project"}},
                    "base": {"ref": "trunk"},
                },
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 0)
        self.assertEqual(set(self.ci.iterdir()), before)
        self.assertTrue((reports / "summary.md").is_file())

    def test_schedule_and_manual_dispatch_reuse_completed_current_result(self) -> None:
        self.fixture.change_source("B\n")
        for name in ("schedule", "workflow_dispatch", "schedule"):
            result, _ = self.event(name, {})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)

    def test_manual_revision_selects_a_specific_new_commit(self) -> None:
        self.fixture.change_source("B\n")
        selected = self.fixture.git("rev-parse", "HEAD")
        self.fixture.change_source("C\n")
        result, _ = self.event("workflow_dispatch", {}, f"--revision={selected}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], selected)

    def summary(self, reports: Path) -> str:
        return (reports / "summary.md").read_text()

    def pr_changing(self, *paths: str) -> None:
        self.fixture.git("checkout", "-qb", "feature")
        for path in paths:
            (self.source / path).parent.mkdir(parents=True, exist_ok=True)
            (self.source / path).write_text("PR change\n")
        self.fixture.commit("PR change")
        self.fixture.git("checkout", "-q", "trunk")

    def test_missing_configuration_checks_as_before(self) -> None:
        self.fixture.git("rm", "-q", ".specular/ci.yml")
        self.fixture.commit("Remove CI configuration")
        self.pr_changing("docs/guide.txt")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("candidate checked", self.summary(reports))
        self.assertIn(
            "The checked branch has no `.specular/ci.yml`, so the defaults apply: `mode: auto`, no `ignore_paths` and"
            " no cost limits.",
            self.summary(reports),
        )
        self.assertEqual(self.calls(), 1)

    def test_missing_configuration_still_skips_drafts(self) -> None:
        self.fixture.git("rm", "-q", ".specular/ci.yml")
        self.fixture.commit("Remove CI configuration")
        self.prepare_pr()
        result, reports = self.open_pr(draft=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| not run: draft |", self.summary(reports))
        self.assertEqual(self.calls(), 0)

    def test_invalid_configuration_fails_without_an_agent(self) -> None:
        self.write_config("trigger:\n  mode: auto\n  mdoe: auto\n")
        result, reports = self.push()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(".specular/ci.yml: unknown key trigger.mdoe", self.summary(reports))
        self.assertEqual(self.calls(), 0)

    def test_pr_configuration_does_not_apply_to_its_own_check(self) -> None:
        self.fixture.git("checkout", "-qb", "feature")
        self.write_config("trigger:\n  mode: auto\n  ignore_paths: ['**']\n")
        self.fixture.change_source("PR change\n")
        self.fixture.git("checkout", "-q", "trunk")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("candidate checked", self.summary(reports))
        self.assertEqual(self.calls(), 1)

    def manual(self, ignore: str = "") -> None:
        self.write_config(f"trigger:\n  mode: manual\n{ignore}")

    def outputs(self, path: Path) -> dict[str, str]:
        """What the check hands to the jobs that write the commit status and the PR comments."""
        lines = iter(path.read_text().splitlines() if path.exists() else [])
        found = {}
        for line in lines:
            if "<<" in line.split("=", 1)[0]:
                key, delimiter = line.split("<<", 1)
                found[key] = "\n".join(iter(lambda: next(lines), delimiter))
            else:
                key, value = line.split("=", 1)
                found[key] = value
        return found

    def status(self, outputs: Path) -> dict[str, str]:
        return {key: value for key, value in self.outputs(outputs).items() if key.startswith("status_")}

    def comment(
        self, *options: str, head: str | None = None, **kwargs: Any
    ) -> tuple[subprocess.CompletedProcess[str], Path, dict[str, str]]:
        """A `/specular run` comment that `specular ci --authorize` accepted."""
        self.last_outputs = outputs = self.fixture.work / f"outputs-{secrets.token_hex(4)}"
        environment = {**kwargs.pop("extra_env", {}), "GITHUB_OUTPUT": str(outputs)}
        head = head or self.fixture.git("rev-parse", "feature")
        result, reports = self.event(
            "issue_comment",
            {"action": "created", "issue": {"number": 7, "pull_request": {}}, "comment": {"body": "/specular run"}},
            f"--requested-head={head}",
            "--requested-branch=trunk",
            "--requested-by=dev",
            *options,
            extra_env=environment,
            **kwargs,
        )
        return result, reports, self.status(outputs)

    def test_manual_mode_does_not_run_a_pr_and_reports_a_passing_status(self) -> None:
        self.manual()
        self.prepare_pr()
        outputs = self.fixture.work / "outputs"
        result, reports = self.open_pr(extra_env={"GITHUB_OUTPUT": str(outputs)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not run: no check was requested", self.summary(reports))
        self.assertEqual(self.calls(), 0)
        self.assertEqual(
            self.status(outputs),
            {
                "status_sha": self.fixture.git("rev-parse", "feature"),
                "status_state": "success",
                "status_description": "not run: comment /specular run to check",
                "status_fails_later_head": "false",
            },
        )

    def push_to_feature(self, text: str) -> None:
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.change_source(text)
        self.fixture.git("checkout", "-q", "trunk")

    def unrequested_status(self, *options: str, **kwargs: Any) -> dict[str, str]:
        outputs = self.fixture.work / f"outputs-{secrets.token_hex(4)}"
        environment = {**kwargs.pop("extra_env", {}), "GITHUB_OUTPUT": str(outputs)}
        result, _ = self.open_pr(*options, extra_env=environment, **kwargs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.status(outputs)

    def test_a_new_push_keeps_a_failure_until_a_check_of_it_passes(self) -> None:
        self.manual()
        self.prepare_pr()
        self.fixture.finding_status("REPRODUCED")
        failed, _, status = self.comment()
        self.assertEqual((failed.returncode, status["status_state"]), (2, "failure"), failed.stdout + failed.stderr)
        # The status job also marks a head pushed while the check ran.
        self.assertEqual(status["status_fails_later_head"], "true")
        failed_head = self.fixture.git("rev-parse", "feature")
        self.push_to_feature("PR change, second try\n")
        status = self.unrequested_status()
        self.assertEqual(status["status_state"], "failure")
        self.assertEqual(
            status["status_description"], f"FAIL on {failed_head[:12]}; comment /specular run to check this version"
        )
        self.assertEqual(self.calls(), 1)
        self.fixture.finding_status("FIXED")
        passed, _, status = self.comment()
        self.assertEqual((passed.returncode, status["status_state"]), (0, "success"), passed.stdout + passed.stderr)
        self.push_to_feature("PR change, third try\n")
        status = self.unrequested_status()
        self.assertEqual(status["status_state"], "success")
        self.assertEqual(status["status_description"], "not run: comment /specular run to check")
        self.assertEqual(self.calls(), 2)

    def test_a_new_head_that_reuses_a_passing_check_clears_the_failure(self) -> None:
        self.manual()
        self.prepare_pr()
        passed, _, status = self.comment()
        self.assertEqual((passed.returncode, status["status_state"]), (0, "success"), passed.stdout + passed.stderr)
        self.fixture.finding_status("REPRODUCED")
        self.push_to_feature("PR change, second try\n")
        failed, _, status = self.comment()
        self.assertEqual((failed.returncode, status["status_state"]), (2, "failure"), failed.stdout + failed.stderr)
        # Back to the first version: its check covers this head, so the failure ends here.
        self.push_to_feature("PR change\n")
        status = self.unrequested_status()
        self.assertEqual(status["status_state"], "success")
        self.assertTrue(status["status_description"].startswith("PASS"), status)
        self.push_to_feature("PR change, third try\n")
        self.assertEqual(self.unrequested_status()["status_description"], "not run: comment /specular run to check")
        self.assertEqual(self.calls(), 2)

    def test_manual_mode_workflow_failure_stays_until_a_check_verifies_the_fix(self) -> None:
        environment = self.workflow()
        self.manual("  ignore_paths:\n    - .specular/**\n")
        self.prepare_pr()
        self.control("report", REPRODUCED)
        failed, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual((failed.returncode, status["status_state"]), (2, "failure"), failed.stdout + failed.stderr)
        # A requested check of a later head that does not mention the bug still fails.
        self.control("report", '{"bugs": []}')
        self.push_to_feature("PR change, second try\n")
        silent, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual((silent.returncode, status["status_state"]), (2, "failure"), silent.stdout + silent.stderr)
        self.control("report", FIXED)
        self.push_to_feature("PR change, third try\n")
        fixed, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual((fixed.returncode, status["status_state"]), (0, "success"), fixed.stdout + fixed.stderr)
        self.assertEqual(len(self.workflow_calls()), 3)

    def test_asking_again_continues_an_unfinished_check_and_reuses_a_finished_one(self) -> None:
        self.manual()
        self.prepare_pr()
        fail = Path(f"{self.fixture.adapter}.fail")
        fail.touch()
        stopped, _, status = self.comment()
        self.assertEqual((stopped.returncode, status["status_state"]), (9, "error"), stopped.stdout + stopped.stderr)
        run = self.fixture.latest()
        fail.unlink()
        continued, _, status = self.comment()
        self.assertEqual(continued.returncode, 0, continued.stdout + continued.stderr)
        self.assertEqual(status["status_state"], "success")
        self.assertTrue(status["status_description"].startswith("PASS: resumed (requested by @dev"), status)
        self.assertEqual((self.calls(), self.fixture.latest()), (2, run))
        reused, reports, status = self.comment()
        self.assertEqual((reused.returncode, status["status_state"]), (0, "success"), reused.stdout + reused.stderr)
        self.assertIn("reused candidate result (requested by @dev", self.summary(reports))
        self.assertEqual(self.calls(), 2)

    def test_asking_again_checks_a_new_version_from_the_start(self) -> None:
        environment = self.workflow()
        self.manual()
        self.prepare_pr()
        self.control("fail")
        self.comment("--workflow", extra_env=environment)
        self.control("fail", None)
        self.push_to_feature("PR change, second try\n")
        checked, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertTrue(status["status_description"].startswith("PASS: candidate checked (requested by @dev"), status)
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update", "update"])

    def merge_queue(
        self, *options: str, extra_env: dict[str, str] | None = None, returncode: int = 0
    ) -> tuple[subprocess.CompletedProcess[str], Path, dict[str, str]]:
        base = self.fixture.git("rev-parse", "trunk")
        head = self.fixture.git("rev-parse", "feature")
        group = self.fixture.git("commit-tree", f"{head}^{{tree}}", "-p", base, "-p", head, "-m", "merge group")
        self.fixture.git("update-ref", "refs/heads/queue", group)
        outputs = self.fixture.work / f"outputs-{secrets.token_hex(4)}"
        result, reports = self.event(
            "merge_group",
            {"action": "checks_requested", "merge_group": {"base_ref": "refs/heads/trunk", "head_sha": group}},
            *options,
            extra_env={**(extra_env or {}), "GITHUB_OUTPUT": str(outputs)},
        )
        self.assertEqual(result.returncode, returncode, result.stdout + result.stderr)
        status = self.status(outputs)
        self.assertEqual(status["status_sha"], group)
        return result, reports, status

    def test_manual_merge_queue_reports_the_checked_result(self) -> None:
        self.manual()
        self.prepare_pr()
        self.comment()
        _, reports, status = self.merge_queue()
        self.assertIn("reused candidate result", self.summary(reports))
        self.assertEqual(status["status_state"], "success")
        self.assertTrue(status["status_description"].startswith("PASS: reused candidate result"), status)
        self.assertEqual(self.calls(), 1)

    def test_manual_merge_queue_without_a_result_passes_as_not_run(self) -> None:
        self.manual()
        self.prepare_pr()
        _, _, status = self.merge_queue()
        self.assertEqual((status["status_state"], status["status_description"]), ("success", "not run: manual mode"))
        self.assertEqual(self.calls(), 0)

    def test_an_unrequested_pr_event_that_stops_early_reports_an_error(self) -> None:
        self.manual()
        # A head with unrelated history cannot be merged into the target, and has no conflicting files.
        self.fixture.git("checkout", "-q", "--orphan", "feature")
        self.fixture.commit("Unrelated history")
        self.fixture.git("checkout", "-q", "trunk")
        outputs = self.fixture.work / "outputs"
        result, _ = self.open_pr(extra_env={"GITHUB_OUTPUT": str(outputs)})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(
            self.status(outputs),
            {
                "status_sha": self.fixture.git("rev-parse", "feature"),
                "status_state": "error",
                "status_description": "Specular CI did not finish",
                "status_fails_later_head": "false",
            },
        )

    def test_a_pr_that_stops_merging_cleanly_keeps_its_failure(self) -> None:
        self.manual()
        self.prepare_pr()
        self.fixture.finding_status("REPRODUCED")
        failed, _, status = self.comment()
        self.assertEqual((failed.returncode, status["status_state"]), (2, "failure"), failed.stdout + failed.stderr)
        failed_head = self.fixture.git("rev-parse", "feature")
        self.fixture.change_source("Conflicting trunk change\n")
        self.push_to_feature("PR change, second try\n")
        status = self.unrequested_status()
        self.assertEqual(status["status_state"], "failure")
        self.assertEqual(
            status["status_description"], f"FAIL on {failed_head[:12]}; comment /specular run to check this version"
        )
        self.assertEqual(self.calls(), 1)

    def test_manual_mode_pr_that_does_not_merge_cleanly_is_not_run(self) -> None:
        self.manual()
        self.prepare_pr()
        self.fixture.change_source("Conflicting trunk change\n")
        for name, request in (("pushed", False), ("requested", True)):
            outputs = self.fixture.work / f"outputs-{name}"
            if request:
                result, _, status = self.comment(extra_env={"GITHUB_OUTPUT": str(outputs)})
            else:
                result, _ = self.open_pr(extra_env={"GITHUB_OUTPUT": str(outputs)})
                status = self.status(outputs)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(status["status_state"], "success")
            self.assertTrue(
                status["status_description"].startswith("not run: the PR does not merge cleanly into trunk")
            )
            self.assertIn("logic.txt", status["status_description"])
        self.assertEqual(self.calls(), 0)

    def test_reopening_or_marking_ready_leaves_the_status(self) -> None:
        self.manual()
        self.prepare_pr()
        self.fixture.finding_status("REPRODUCED")
        self.comment()
        for action in ("reopened", "ready_for_review"):
            self.assertEqual(self.unrequested_status(action=action), {})
        self.assertEqual(self.calls(), 1)

    def test_an_unrequested_event_reports_the_result_that_covers_the_head(self) -> None:
        self.manual()
        self.prepare_pr()
        self.comment()
        status = self.unrequested_status(action="opened")
        self.assertEqual(status["status_state"], "success")
        self.assertTrue(status["status_description"].startswith("PASS: "), status)
        self.assertEqual(self.calls(), 1)

    def test_auto_mode_reports_no_status(self) -> None:
        self.prepare_pr()
        outputs = self.fixture.work / "outputs"
        result, _ = self.open_pr(extra_env={"GITHUB_OUTPUT": str(outputs)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.status(outputs), {})

    def test_requested_check_ignores_the_filters_and_sets_the_status(self) -> None:
        self.manual("  ignore_paths: ['docs/**']\n")
        self.pr_changing("docs/guide.txt")
        result, reports, status = self.comment()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertIn(
            "candidate checked (requested by @dev; also covers 1 unchecked commit on trunk)", self.summary(reports)
        )
        self.assertEqual(status["status_sha"], self.fixture.git("rev-parse", "feature"))
        self.assertEqual(status["status_state"], "success")
        self.assertTrue(status["status_description"].startswith("PASS: candidate checked"), status)

    def test_requested_check_is_reused_after_the_merge(self) -> None:
        self.manual()
        self.prepare_pr()
        checked, _, _ = self.comment()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        merged = self.squash()
        pushed, reports = self.push()
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertIn("inherited PR result", self.summary(reports))
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], merged)

    def test_manual_mode_push_without_a_result_is_not_run(self) -> None:
        self.manual()
        previous = CIStore(self.ci).current()["source_commit"]
        self.fixture.change_source("unchecked change\n")
        result, reports = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not run: manual mode", self.summary(reports))
        self.assertEqual(self.calls(), 0)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], previous)

    def test_manual_mode_reuses_a_requested_check_of_ignored_paths(self) -> None:
        self.manual("  ignore_paths: ['docs/**']\n")
        self.pr_changing("docs/guide.txt")
        self.comment()
        merged = self.squash()
        pushed, reports = self.push()
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertIn("inherited PR result", self.summary(reports))
        self.assertEqual(CIStore(self.ci).current()["source_commit"], merged)
        self.assertEqual(self.calls(), 1)

    def test_manual_mode_push_of_unchecked_ignored_paths_names_the_reason(self) -> None:
        self.manual("  ignore_paths: ['docs/**']\n")
        self.event("workflow_dispatch", {})  # The model covers the configuration.
        previous = CIStore(self.ci).current()["source_commit"]
        (self.source / "docs").mkdir()
        (self.source / "docs/guide.txt").write_text("Guide\n")
        self.fixture.commit("Docs")
        result, reports = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| not run: only ignored paths changed since the current model |", self.summary(reports))
        self.assertEqual(CIStore(self.ci).current()["source_commit"], previous)
        self.assertEqual(self.calls(), 1)

    def test_manual_mode_dispatch_checks_the_branch(self) -> None:
        self.manual()
        self.fixture.change_source("dispatched change\n")
        result, reports = self.event("workflow_dispatch", {})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], self.fixture.git("rev-parse", "HEAD"))

    def test_comment_in_auto_mode_is_not_run(self) -> None:
        self.prepare_pr()
        result, reports, status = self.comment()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not run: manual commands are off", self.summary(reports))
        self.assertEqual((self.calls(), status), (0, {}))

    def test_comment_event_needs_the_accepted_request(self) -> None:
        result, reports = self.event("issue_comment", {"action": "created", "issue": {"number": 7}})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("needs --requested-head", self.summary(reports))

    def test_draft_pr_is_not_run(self) -> None:
        self.prepare_pr()
        result, reports = self.open_pr(draft=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| not run: draft |", self.summary(reports))
        self.assertEqual(self.calls(), 0)

    def test_pr_changing_only_ignored_paths_is_not_run(self) -> None:
        self.write_config("trigger:\n  mode: auto\n  ignore_paths: ['docs/**', '*.md']\n")
        self.pr_changing("docs/guide.txt", "src/README.md")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| not run: only ignored paths changed |", self.summary(reports))
        self.assertEqual(self.calls(), 0)

    def test_pr_changing_another_path_is_checked(self) -> None:
        self.write_config("trigger:\n  mode: auto\n  ignore_paths: ['docs/**']\n")
        self.pr_changing("docs/guide.txt", "logic.txt")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("candidate checked", self.summary(reports))
        self.assertNotIn("the defaults apply", self.summary(reports))
        self.assertEqual(self.calls(), 1)

    def push_config_ignoring_docs(self) -> None:
        self.write_config("trigger:\n  mode: auto\n  ignore_paths: ['docs/**']\n")
        result, _ = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)

    def test_push_of_only_ignored_paths_is_not_run_and_the_next_check_covers_it(self) -> None:
        self.push_config_ignoring_docs()
        (self.source / "docs").mkdir()
        (self.source / "docs/guide.txt").write_text("New requirement\n")
        self.fixture.commit("Document a requirement")
        result, reports = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| not run: only ignored paths changed since the current model |", self.summary(reports))
        self.assertEqual(self.calls(), 1)
        self.fixture.change_source("Code change\n")
        result, reports = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 2)
        row = re.search(r"\| checked \| \S+ \| (\S+) \|", self.summary(reports))
        assert row is not None
        run = self.ci / "runs" / row.group(1)
        self.assertIn("docs/guide.txt", (run / "source.diff").read_text())
        prompt = next(run.glob("**/.incremental-prompt.md")).read_text()
        self.assertIn("files that CI did not check on their own", prompt)

    def test_merge_queue_of_only_ignored_paths_is_not_run(self) -> None:
        self.push_config_ignoring_docs()
        self.pr_changing("docs/guide.txt")
        base = self.fixture.git("rev-parse", "trunk")
        head = self.fixture.git("rev-parse", "feature")
        group = self.fixture.git("commit-tree", f"{head}^{{tree}}", "-p", base, "-p", head, "-m", "merge group")
        self.fixture.git("update-ref", "refs/heads/queue", group)
        result, reports = self.event(
            "merge_group",
            {"action": "checks_requested", "merge_group": {"base_ref": "refs/heads/trunk", "head_sha": group}},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| not run: only ignored paths changed since the current model |", self.summary(reports))
        self.assertEqual(self.calls(), 1)

    def test_pr_of_only_ignored_paths_passes_the_required_status(self) -> None:
        environment = self.workflow()
        self.write_config("trigger:\n  mode: auto\n  ignore_paths: ['docs/**']\n")
        self.pr_changing("docs/guide.txt")
        outputs = self.fixture.work / "outputs"
        result, _ = self.open_pr("--workflow", extra_env={**environment, "GITHUB_OUTPUT": str(outputs)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.status(outputs),
            {
                "status_sha": self.fixture.git("rev-parse", "feature"),
                "status_state": "success",
                "status_description": "not run: only ignored paths changed",
                "status_fails_later_head": "false",
            },
        )
        self.assertEqual(self.workflow_calls(), [])

    def test_draft_pr_gets_no_status_that_would_pass_once_it_is_ready(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        outputs = self.fixture.work / "outputs"
        result, _ = self.open_pr("--workflow", draft=True, extra_env={**environment, "GITHUB_OUTPUT": str(outputs)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.status(outputs), {})

    def test_auto_merge_queue_keeps_the_failure_of_the_checked_pr(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        checked, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 2, checked.stdout + checked.stderr)
        _, _, status = self.merge_queue("--workflow", extra_env=environment, returncode=2)
        self.assertEqual(status["status_state"], "failure")
        self.assertEqual(status["status_description"], "FAIL: reused candidate result")
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_auto_merge_queue_without_a_checked_pr_passes_as_not_run(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        _, _, status = self.merge_queue("--workflow", extra_env=environment)
        self.assertEqual(status["status_state"], "success")
        self.assertEqual(status["status_description"], "not run: the update workflow does not check merge queue groups")
        self.assertNotIn("status_base", status)

    def test_auto_merge_queue_of_only_ignored_paths_passes_the_required_status(self) -> None:
        environment = self.workflow()
        self.write_config("trigger:\n  mode: auto\n  ignore_paths: ['docs/**', '.specular/**']\n")
        self.pr_changing("docs/guide.txt")
        _, _, status = self.merge_queue("--workflow", extra_env=environment)
        self.assertEqual(status["status_state"], "success")
        self.assertEqual(status["status_description"], "not run: only ignored paths changed since the current model")

    def test_pr_that_does_not_merge_cleanly_is_not_run(self) -> None:
        self.prepare_pr()
        self.fixture.change_source("Conflicting branch change\n")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        row = self.summary(reports)
        self.assertIn("| not run: the PR does not merge cleanly into trunk (conflicts in ", row)
        self.assertIn("); merge or rebase it first |", row)
        self.assertIn("logic.txt", row)
        self.assertEqual(self.calls(), 0)
        # The aborted merge leaves nothing behind: once the PR merges the target, it is checked.
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.git("merge", "-q", "-X", "ours", "--no-edit", "trunk")
        self.fixture.git("checkout", "-q", "trunk")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| candidate checked | PASS |", self.summary(reports))
        self.assertEqual(self.calls(), 1)

    def test_event_for_an_older_pr_commit_is_not_run(self) -> None:
        self.prepare_pr()
        older = self.fixture.git("rev-parse", "feature")
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.change_source("Newer PR change\n")
        self.fixture.git("checkout", "-q", "trunk")
        result, reports = self.open_pr(head=older)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| not run: a newer commit is on the PR |", self.summary(reports))
        self.assertEqual(self.calls(), 0)

    def test_pr_moving_a_file_into_ignored_paths_is_checked(self) -> None:
        self.write_config("trigger:\n  mode: auto\n  ignore_paths: ['docs/**']\n")
        self.fixture.git("checkout", "-qb", "feature")
        (self.source / "docs").mkdir()
        self.fixture.git("mv", "logic.txt", "docs/logic.txt")
        self.fixture.commit("Move the logic into docs")
        self.fixture.git("checkout", "-q", "trunk")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("candidate checked", self.summary(reports))
        self.assertEqual(self.calls(), 1)

    def test_event_after_a_force_push_to_other_history_is_checked(self) -> None:
        self.prepare_pr()
        older = self.fixture.git("rev-parse", "feature")
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.git("commit", "-q", "--amend", "-m", "Rewritten PR change")
        self.fixture.git("checkout", "-q", "trunk")
        result, reports = self.open_pr(head=older)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("candidate checked", self.summary(reports))
        self.assertEqual(self.calls(), 1)

    def workflow(self) -> dict[str, str]:
        """Point --workflow at a fixture update workflow that records each start and resume. A step costs $1.

        It keeps the real bug history of the workflow: it records each check there with the bugs of the control
        file report, and record-merge is the workflow's own. The calls file leaves out the bug history options;
        the history file has them, for each start and record-merge.
        """
        control = self.fixture.work / "workflow"
        control.mkdir(exist_ok=True)
        java = control / "java"
        java.write_text('#!/bin/sh\necho "openjdk version \\"${FAKE_JAVA_VERSION-21.0.13}\\""\n')
        java.chmod(0o755)
        script = control / "run.py"
        script.write_text(
            "import json, os, runpy, shutil, sys, time\nfrom pathlib import Path\n"
            f"WORKFLOW = {str(update_workflow.WORKFLOW)!r}\n"
            "sys.path.insert(0, WORKFLOW)\n"
            "import bug_records\n"
            "control = Path(__file__).parent\n"
            "HISTORY = ('--ci-dir=', '--base=', '--revision=', '--pr=', '--pr-base=', '--pr-revision=')\n"
            "history = {arg[2:].partition('=')[0]: arg.partition('=')[2] for arg in sys.argv[1:] if arg.startswith(HISTORY)}\n"
            "if sys.argv[1] == 'last-complete-check':  # A query, not a record of the history file\n"
            "    sys.argv[0] = os.path.join(WORKFLOW, 'run.py')\n"
            "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
            "if history:\n"
            "    with (control / 'history').open('a') as stream:\n"
            "        shown = {key: value for key, value in history.items() if key != 'ci-dir'}\n"
            "        stream.write(json.dumps({'command': sys.argv[1], **shown}) + '\\n')\n"
            "if sys.argv[1] in ('record-merge', 'ignore'):\n"
            "    sys.argv[0] = os.path.join(WORKFLOW, 'run.py')\n"
            "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
            "# Its adapters check the CI lease that Specular passes down.\n"
            "for key in ('SPECULAR_CI_LOCK_FD', 'SPECULAR_RUN_LOCK_FD', 'SPECULAR_CI_EVENT_LOCK_FD'):\n"
            "    if key != 'SPECULAR_CI_EVENT_LOCK_FD' or key in os.environ:\n"
            "        os.fstat(int(os.environ[key]))\n"
            "with (control / 'calls').open('a') as stream:\n"
            "    shown = [arg for arg in sys.argv[1:] if not arg.startswith(('/', *HISTORY))]\n"
            "    stream.write(' '.join(shown) + '\\n')\n"
            "command, *paths = [arg for arg in sys.argv[1:] if not arg.startswith('--')]\n"
            "run = Path(paths[-1])\n"
            "spec = run / 'spec'\n"
            "if command == 'update':\n"
            "    case = Path(paths[0])\n"
            "    for name in ('old-source', 'new-source', 'spec/base.tla', 'model-scope.md', 'update.patch'):\n"
            "        assert (case / name).exists(), name\n"
            "    ahead = history.get('pr-base', history['base']) != history['base']\n"
            "    assert (case / 'main-source').exists() == ahead\n"
            "    (control / 'last-spec.tla').write_text((case / 'spec/base.tla').read_text())\n"
            "    (control / 'last-source.txt').write_text((case / 'new-source/logic.txt').read_text())\n"
            "    shutil.copytree(case / 'spec', spec)\n"
            "    (run / 'evidence').mkdir()\n"
            "    seen = case / 'evidence/checks'\n"
            "    checks = int(seen.read_text()) if seen.exists() else 0\n"
            "    (run / 'evidence/checks').write_text(str(checks + 1))\n"
            "    steps = int((control / 'steps').read_text()) if (control / 'steps').exists() else 1\n"
            "    state = {'case': str(case), 'turns': [], 'usage': {}, 'todo': [f'step-{number}' for number in range(steps)]}\n"
            "    pr = int(history['pr']) if 'pr' in history else None\n"
            "    ci = bug_records.context(Path(history['ci-dir']), history['base'], history['revision'], pr, history.get('pr-base'))\n"
            "    bug_records.begin(run, ci)\n"
            "    state['ci'] = ci\n"
            "else:\n"
            "    assert command == 'resume'\n"
            "    state = json.loads((run / 'run.json').read_text())\n"
            "    assert state['status'] not in ('completed', 'needs_review')\n"
            "for arg in sys.argv[1:]:\n"
            "    if arg.startswith('--cost-limit='):\n"
            "        limit = arg.partition('=')[2]\n"
            "        state['limit'] = None if limit == 'none' else float(limit)\n"
            "\n"
            "def finish(status, code):\n"
            "    state['status'] = status\n"
            "    (run / 'run.json').write_text(json.dumps(state))\n"
            "    sys.exit(code)\n"
            "\n"
            "while state['todo']:\n"
            "    unpriced = any('unpriced' in turn for turn in state['usage'].values())\n"
            "    if state.get('limit') and (unpriced or len(state['turns']) >= state['limit']):\n"
            "        finish('incomplete', 3)\n"
            "    if (control / 'fail').exists():\n"
            "        finish('failed', 1)\n"
            "    state['turns'].append(f'turn-{len(state[\"turns\"])}')\n"
            "    state['status'] = 'running ' + state['turns'][-1]\n"
            "    (run / 'run.json').write_text(json.dumps(state))\n"
            "    if (control / 'hang').exists():\n"
            "        (control / 'pid').write_text(str(os.getpid()))\n"
            "        time.sleep(60)\n"
            "    price = {'unpriced': True} if (control / 'unpriced').exists() else {'cost_usd': 1.0}\n"
            "    state['usage'][state['turns'][-1]] = {'started': time.time(), 'seconds': 60.0, 'complete': 'cost_usd' in price, **price}\n"
            "    del state['todo'][0]\n"
            "with (spec / 'base.tla').open('a') as stream:\n"
            "    stream.write('\\\\* updated\\n')\n"
            "review = ['Fixture review note'] if (control / 'review').exists() else []\n"
            "left = [{'id': 'R1', 'what': note} for note in review]\n"
            "(run / 'open.json').write_text(json.dumps({'entries': left}))\n"
            "# The agent's report on this revision, and whether the check is incomplete.\n"
            "report = (control / 'report').read_text() if (control / 'report').exists() else '{\"bugs\": []}'\n"
            "incomplete = (control / 'incomplete').exists()\n"
            "result = bug_records.publish(run, state['ci'], bug_records.parse(report), review=bool(review),\n"
            "                             incomplete=incomplete, tlc_incomplete=(control / 'tlc-timeout').exists())\n"
            "finish('completed', 0) if result['verdict'] == 'PASS' else finish('needs_review', 2)\n"
        )
        return {"SPECULAR_WORKFLOW_RUN": str(script), "PATH": f"{control}{os.pathsep}{os.environ['PATH']}"}

    def fixture_jars(self) -> dict[str, str]:
        environment = {}
        for key, name in (("TLA2TOOLS", jars.TLC), ("TLC_COMMUNITY_MODULES", jars.COMMUNITY)):
            environment[key] = str(self.fixture.work / f"local-{name}")
            with zipfile.ZipFile(environment[key], "w") as jar:
                for entry in jars.CONTENTS[name]:
                    jar.writestr(entry, b"fixture")
        return environment

    def workflow_calls(self) -> list[str]:
        calls = self.fixture.work / "workflow/calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def test_workflow_preflight_does_not_consume_a_push_attempt(self) -> None:
        environment = {**self.workflow(), **self.fixture_jars()}
        self.fixture.change_source("one\n")
        missing = str(self.fixture.work / "missing.jar")
        damaged = self.fixture.work / "damaged.jar"
        damaged.write_bytes(Path(environment["TLA2TOOLS"]).read_bytes().replace(b"fixture", b"corrupt", 1))
        for key, value, message in (
            ("TLA2TOOLS", "", "TLA2TOOLS"),
            ("TLA2TOOLS", missing, "TLA2TOOLS"),
            ("TLA2TOOLS", environment["SPECULAR_WORKFLOW_RUN"], "TLA2TOOLS"),
            ("TLA2TOOLS", str(damaged), "TLA2TOOLS"),
            ("TLC_COMMUNITY_MODULES", missing, "TLC_COMMUNITY_MODULES"),
            ("TLC_COMMUNITY_MODULES", environment["TLA2TOOLS"], "TLC_COMMUNITY_MODULES"),
            ("FAKE_JAVA_VERSION", "", "Java 21"),
            ("FAKE_JAVA_VERSION", "17.0.1", "Java 21"),
        ):
            with self.subTest(key=key, value=value):
                failed, reports = self.push_workflow({**environment, key: value})
                self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
                self.assertIn(message, self.summary(reports))
                self.assertEqual(list((self.ci / ".github-ci/attempts").glob("*.json")), [])
                self.assertEqual(self.workflow_calls(), [])
                self.assertEqual(self.calls(), 0)

        retried, reports = self.push_workflow(environment)
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertEqual(len(self.workflow_calls()), 1)
        self.assertRegex((reports / "summary.md").read_text(), r"\| checked \| PASS \|")

        reused, reports = self.push_workflow({**environment, "FAKE_JAVA_VERSION": ""})
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("reused current result", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_missing_default_workflow_does_not_consume_a_pr_attempt(self) -> None:
        environment = self.workflow()
        script = environment.pop("SPECULAR_WORKFLOW_RUN")
        claude = self.fixture.work / "workflow/claude"
        claude.write_text("#!/bin/sh\nexit 0\n")
        claude.chmod(0o755)
        options = ("--workflow", "--agent=claude-code")
        self.prepare_pr()
        failed, reports = self.open_pr(*options, extra_env=environment)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("run.py", self.summary(reports))
        self.assertEqual(list((self.ci / ".github-ci/attempts").glob("*.json")), [])

        # Keep the fixture's call log outside the directory hashed for result reuse.
        workflow = self.root / "research/ci-evolution/model-maintenance"
        workflow.mkdir(parents=True)
        (workflow / "run.py").write_text(f"import runpy\nrunpy.run_path({script!r})\n")
        retried, reports = self.open_pr(*options, extra_env=environment)
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertEqual(len(self.workflow_calls()), 1)
        self.assertIn("| candidate checked | PASS |", self.summary(reports))

    def test_pr_check_with_the_workflow_itself(self) -> None:
        """All parts but the LLM: the workflow's own run.py, Specular's adapter and a stand-in for the Claude CLI."""
        environment = {**self.workflow(), **self.fixture_jars()}
        environment["SPECULAR_WORKFLOW_RUN"] = str(update_workflow.WORKFLOW / "run.py")
        claude = self.fixture.work / "workflow/claude"
        claude.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\nfrom pathlib import Path\n"
            "work, text = Path.cwd(), sys.stdin.read()\n"
            "name = work.parent.name\n"
            "saved = Path(os.environ['CLAUDE_CONFIG_DIR'], f'projects/p/s-{name}.jsonl')\n"
            "saved.parent.mkdir(parents=True, exist_ok=True)\n"
            "saved.touch()\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-' + name}), flush=True)\n"
            "answer = json.dumps(dict.fromkeys(('behavior', 'promise', 'risk', 'component'), 'no'))\n"
            "if name == 'update':\n"
            "    with (work / 'spec/base.tla').open('a') as stream:\n"
            "        stream.write('\\\\* ' + (work / 'new-source/logic.txt').read_text())\n"
            f"    answer = {REPRODUCED!r}\n"
            "done = {'type': 'result', 'subtype': 'success', 'is_error': False, 'num_turns': 1, 'result': answer}\n"
            "print(json.dumps({**done, 'session_id': 's-' + name, 'total_cost_usd': 0.25}))\n"
        )
        claude.chmod(0o755)
        self.prepare_pr()
        failed, reports = self.open_pr(
            "--workflow", "--agent=claude-code", "--model=fixture-model", model=None, extra_env=environment
        )
        self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        self.assertRegex(self.summary_row(reports), r"\| FAIL \|.*\$0\.50")
        self.assertIn("A retry gets a stale lease", next(reports.glob("*/ci-report.md")).read_text())
        run = self.fixture.latest()
        state = json.loads((run / "workflow/run.json").read_text())
        self.assertEqual((state["model"], state["effort"], len(state["turns"])), ("fixture-model", "medium", 2))
        model = CIStore(self.ci).snapshot(json.loads((run / "ci-result.json").read_text())["snapshot"])["model_path"]
        self.assertTrue((Path(model) / "spec/base.tla").read_text().endswith("\\* PR change\n"))

    def workflow_history(self) -> list[dict[str, str]]:
        """The bug history options of each start and record-merge, without --ci-dir."""
        history = self.fixture.work / "workflow/history"
        return [json.loads(line) for line in history.read_text().splitlines()] if history.exists() else []

    def tree(self, revision: str) -> str:
        return self.fixture.git("rev-parse", f"{revision}^{{tree}}")

    def workflow_push(
        self, environment: dict[str, str], *options: str
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        head = self.fixture.git("rev-parse", "HEAD")
        return self.event(
            "push", {"ref": "refs/heads/trunk", "after": head}, "--workflow", *options, extra_env=environment
        )

    def pr_push(self, text: str) -> None:
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.change_source(text)
        self.fixture.git("checkout", "-q", "trunk")

    def test_workflow_checks_a_push_and_the_next_update_starts_from_its_model(self) -> None:
        environment = self.workflow()
        base = self.tree("HEAD")
        self.fixture.change_source("one\n")
        result, reports = self.event(
            "push",
            {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")},
            "--workflow",
            extra_env=environment,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.workflow_calls(), ["update --agent=fake --model=fixture-model --effort=high"])
        self.assertEqual(self.workflow_history(), [{"command": "update", "base": base, "revision": self.tree("HEAD")}])
        self.assertEqual(self.calls(), 0)
        self.assertRegex((reports / "summary.md").read_text(), r"\| checked \| PASS \|")
        current = CIStore(self.ci).current()
        self.assertEqual(current["source_commit"], self.fixture.git("rev-parse", "HEAD"))
        self.assertTrue((Path(current["model_path"]) / "spec/base.tla").read_text().endswith("\\* updated\n"))
        self.fixture.change_source("two\n")
        again, _ = self.event(
            "push",
            {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")},
            "--workflow",
            extra_env=environment,
        )
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertTrue((self.fixture.work / "workflow/last-spec.tla").read_text().endswith("\\* updated\n"))
        self.assertEqual((self.fixture.work / "workflow/last-source.txt").read_text(), "two\n")

    def test_workflow_reproduced_bug_fails_the_check(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.fixture.change_source("one\n")
        result, reports = self.event(
            "push",
            {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")},
            "--workflow",
            extra_env=environment,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertRegex((reports / "summary.md").read_text(), r"\| checked \| FAIL \|")
        self.assertEqual(CIStore(self.ci).current()["source_commit"], self.fixture.git("rev-parse", "HEAD"))

    def test_workflow_failure_is_incomplete_and_keeps_the_model(self) -> None:
        environment = self.workflow()
        (self.fixture.work / "workflow/fail").write_text("")
        previous = (self.ci / "current").resolve()
        self.fixture.change_source("one\n")
        result, reports = self.event(
            "push",
            {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")},
            "--workflow",
            extra_env=environment,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex((reports / "summary.md").read_text(), r"\| incomplete \|")
        self.assertEqual((self.ci / "current").resolve(), previous)

    def test_workflow_pr_result_is_inherited_after_squash(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        checked, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(len(self.workflow_calls()), 1)
        self.squash()
        pushed, reports = self.workflow_push(environment, "--merged-pr=7")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertEqual(len(self.workflow_calls()), 1)
        self.assertIn("| inherited PR result | PASS |", self.summary_row(reports))

    def test_workflow_merge_without_the_pr_number_finds_the_pr_check_by_its_tree(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        checked, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.squash()
        # For example, the job that finds the merged PR failed.
        pushed, reports = self.workflow_push(environment)
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertEqual(len(self.workflow_calls()), 1)
        self.assertIn(
            "| inherited PR result (matched by files; the merged PR is unknown) | PASS |", self.summary_row(reports)
        )

    def test_workflow_review_notes_without_bugs_warn_and_reach_the_report(self) -> None:
        environment = self.workflow()
        (self.fixture.work / "workflow/review").write_text("")
        self.fixture.change_source("Reviewed change\n")
        result, reports = self.event(
            "push",
            {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")},
            "--workflow",
            extra_env=environment,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex((reports / "summary.md").read_text(), r"\| checked \| WARNING \|")
        report = next(reports.glob("*/ci-report.md")).read_text()
        self.assertIn("Fixture review note", report)

    def test_workflow_pr_keeps_failing_until_a_push_verifies_the_fix(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        introduced, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(introduced.returncode, 2, introduced.stdout + introduced.stderr)
        self.assertIn("| candidate checked | FAIL |", self.summary_row(reports))
        checked = self.workflow_history()[-1]
        self.assertEqual(
            {key: checked[key] for key in ("command", "base", "pr", "pr-base")},
            {"command": "update", "base": self.tree("trunk"), "pr": "7", "pr-base": self.tree("trunk")},
        )
        # A push that does not mention the bug does not clear the failure.
        self.control("report", '{"bugs": []}')
        self.pr_push("Documentation of the PR change\n")
        silent, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(silent.returncode, 2, silent.stdout + silent.stderr)
        self.assertIn("| candidate checked | FAIL |", self.summary_row(reports))
        self.control("report", FIXED)
        self.pr_push("Fixed PR change\n")
        fixed, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(fixed.returncode, 0, fixed.stdout + fixed.stderr)
        self.assertIn("| candidate checked | PASS |", self.summary_row(reports))
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=7")
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertIn("| inherited PR result | PASS |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 3)
        self.assertEqual(self.workflow_history()[-1]["command"], "record-merge")

    def ignore_comment(
        self,
        environment: dict[str, str],
        bug_id: str,
        *,
        head: str = "feature",
        base: str = "trunk",
        created: str = "2099-01-01T00:00:00Z",
        reason: str = "Allowed by design",
        number: int = 7,
    ) -> tuple[subprocess.CompletedProcess[str], Path, str]:
        output = self.fixture.work / f"ignore-{secrets.token_hex(4)}"
        result, reports = self.event(
            "issue_comment",
            {
                "action": "created",
                "issue": {"number": number, "pull_request": {}},
                "comment": {
                    "id": 100,
                    "created_at": created,
                    "user": {"login": "dev"},
                    "body": f"/specular ignore {bug_id} {reason}",
                },
            },
            "--workflow",
            "--requested-branch=trunk",
            "--requested-by=dev",
            f"--requested-head={self.fixture.git('rev-parse', head)}",
            f"--requested-base={self.fixture.git('rev-parse', base)}",
            extra_env={**environment, "GITHUB_OUTPUT": str(output)},
            model=None,
        )
        return result, reports, output.read_text() if output.exists() else ""

    def test_ignore_comment_updates_the_report_reuse_and_merge_without_running_an_agent(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        failed, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(failed.returncode, 2, failed.stderr)
        run = self.fixture.latest()
        bug = json.loads((run / "workflow/ci-bugs.json").read_text())["bugs"][0]["id"]
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.git("commit", "-q", "--allow-empty", "-m", "Same tree, new PR head")
        self.fixture.git("checkout", "-q", "trunk")
        reused, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(reused.returncode, 2, reused.stderr)
        rejected, _, untouched = self.ignore_comment(environment, bug, head="feature^")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(untouched, "")
        result, reports, output = self.ignore_comment(environment, bug)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status_state=success", output)
        self.assertIn("### Specular CI: Passed", output)
        self.assertIn(f"Ignored {bug} by dev", (reports / run.name / "ci-report.md").read_text())
        self.assertEqual(json.loads((reports / run.name / "ci-result.json").read_text())["verdict"], "PASS")
        again, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=7")
        self.assertEqual(merged.returncode, 0, merged.stderr)
        self.assertIn("| inherited PR result | PASS |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_feedback_after_empty_target_commit_requires_a_new_comment(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        self.assertEqual(self.open_pr("--workflow", extra_env=environment)[0].returncode, 2)
        run = self.fixture.latest()
        bug = json.loads((run / "workflow/ci-bugs.json").read_text())["bugs"][0]["id"]
        record = self.ci / ".github-ci/prs/7.json"
        before = json.loads(record.read_text())
        self.fixture.git("commit", "-q", "--allow-empty", "-m", "Same target files")
        rejected, _, _ = self.ignore_comment(environment, bug)
        self.assertNotEqual(rejected.returncode, 0)
        reused, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(reused.returncode, 2, reused.stderr)
        self.assertIn("reused candidate result", self.summary_row(reports))
        self.assertGreater(json.loads(record.read_text())["reviewed_at"], before["reviewed_at"])
        stale_comments: list[dict[str, Any]] = [{"base": "trunk^"}, {"created": "2020-01-01T00:00:00Z"}]
        for stale in stale_comments:
            rejected, _, output = self.ignore_comment(environment, bug, **stale)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(output, "")
        accepted, _, output = self.ignore_comment(environment, bug)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("status_state=success", output)
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_changed_target_tree_cannot_rebind_feedback_even_if_the_merge_tree_matches(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        self.fixture.git("checkout", "-q", "feature")
        (self.source / "shared.txt").write_text("shared change\n")
        self.fixture.commit("Change on PR")
        self.fixture.git("checkout", "-q", "trunk")
        self.assertEqual(self.open_pr("--workflow", extra_env=environment)[0].returncode, 2)
        first = self.workflow_history()[-1]
        (self.source / "shared.txt").write_text("shared change\n")
        self.fixture.commit("Same change on target")
        self.assertEqual(self.open_pr("--workflow", extra_env=environment)[0].returncode, 2)
        latest = self.workflow_history()[-1]
        self.assertEqual(latest["revision"], first["revision"])
        self.assertNotEqual(latest["pr-base"], first["pr-base"])
        self.assertEqual(len(self.workflow_calls()), 2)

    def test_ignore_after_tlc_timeout_keeps_the_check_incomplete(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.control("tlc-timeout")
        self.prepare_pr()
        self.assertEqual(self.open_pr("--workflow", extra_env=environment)[0].returncode, 2)
        run = self.fixture.latest()
        bug = json.loads((run / "workflow/ci-bugs.json").read_text())["bugs"][0]["id"]
        for _ in range(2):  # Retrying the same comment must not lose the decision or turn the check green.
            result, reports, output = self.ignore_comment(environment, bug)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("status_state=error", output)
            self.assertIn("### Specular CI: Incomplete", output)
            self.assertIn(f"Ignored `{bug}`", output)
            receipt = json.loads((reports / run.name / "ci-result.json").read_text())
            self.assertFalse(receipt["complete"])
            self.assertEqual(receipt["verdict"], "INCOMPLETE")
            self.assertIn("| INCOMPLETE |", self.summary_row(reports))
            report = (reports / run.name / "ci-report.md").read_text()
            self.assertIn("TLC did not finish", report)
            self.assertEqual(report.count(f"Ignored {bug} by dev"), 1)
        repeated, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(repeated.returncode, 1, repeated.stderr)
        self.assertIn("| INCOMPLETE |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 1)
        self.squash()
        self.control("report", '{"bugs": []}')
        self.control("tlc-timeout", None)
        _, reports = self.workflow_push(environment)
        self.assertNotIn("inherited PR result", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 2)

    def reported_manual_bug(self, environment: dict[str, str]) -> str:
        self.manual()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        failed, _, _ = self.comment("--workflow", extra_env=environment)
        self.assertEqual(failed.returncode, 2, failed.stderr)
        report = json.loads((self.fixture.latest() / "workflow/ci-bugs.json").read_text())
        return str(report["bugs"][0]["id"])

    def test_ignore_after_timeout_does_not_fail_a_later_unchecked_push(self) -> None:
        environment = self.workflow()
        self.control("tlc-timeout")
        bug = self.reported_manual_bug(environment)
        ignored, _, output = self.ignore_comment(environment, bug)
        self.assertEqual(ignored.returncode, 1, ignored.stderr)
        self.assertIn("status_description=INCOMPLETE", output)
        self.push_to_feature("Later change\n")
        status = self.unrequested_status("--workflow", extra_env=environment)
        self.assertEqual(status["status_state"], "success")
        self.assertEqual(status["status_description"], "not run: comment /specular run to check")
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_agent_that_the_update_workflow_does_not_support_is_refused_before_the_check_starts(self) -> None:
        environment = self.workflow()
        # The real workflow, and a CLI for each agent, so that only the agent is wrong.
        (self.root / "research").symlink_to(update_workflow.ROOT / "research")
        for cli in ("copilot", "opencode"):
            tool = self.fixture.work / "workflow" / cli
            tool.write_text("#!/bin/sh\nexit 0\n")
            tool.chmod(0o755)
        self.fixture.change_source("one\n")
        head = self.fixture.git("rev-parse", "HEAD")
        event = {"ref": "refs/heads/trunk", "after": head}
        runs = set((self.ci / "runs").iterdir())
        for agent in ("copilot-cli", "opencode"):
            with self.subTest(agent=agent):
                refused, reports = self.event(
                    "push", event, "--workflow", f"--agent={agent}", extra_env={"PATH": environment["PATH"]}
                )
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                summary = self.summary(reports)
                self.assertIn(f"The update workflow runs with codex or claude-code, not {agent}.", summary)
                self.assertIn("SPECULAR_CI_WORKFLOW to 0", summary)
                self.assertEqual(list((self.ci / ".github-ci/attempts").glob("*.json")), [])
                self.assertEqual(set((self.ci / "runs").iterdir()), runs)

        checked, reports = self.push_workflow(environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn("| checked | PASS |", self.summary_row(reports))

    def test_preflight_rejection_preserves_feedback_on_the_reused_check(self) -> None:
        environment = self.workflow()
        bug = self.reported_manual_bug(environment)
        missing = {**environment, "TLA2TOOLS": str(self.fixture.work / "missing.jar")}
        rejected, reports, _ = self.comment("--workflow", extra_env=missing, model="other")
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn("TLA2TOOLS", self.summary(reports))
        reused, reports, _ = self.comment("--workflow", extra_env=environment)
        self.assertEqual(reused.returncode, 2, reused.stderr)
        self.assertIn("reused candidate result", self.summary_row(reports))
        ignored, _, output = self.ignore_comment(environment, bug)
        self.assertEqual(ignored.returncode, 0, ignored.stderr)
        self.assertIn("status_description=PASS", output)
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_unfinished_recheck_blocks_old_feedback_but_keeps_the_pr_failure(self) -> None:
        environment = self.workflow()
        bug = self.reported_manual_bug(environment)
        self.control("fail")
        unfinished, _, _ = self.comment("--workflow", extra_env=environment, model="other")
        self.assertEqual(unfinished.returncode, 1, unfinished.stderr)
        rejected, _, output = self.ignore_comment(environment, bug)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(output, "")
        self.push_to_feature("Later change\n")
        status = self.unrequested_status("--workflow", extra_env=environment)
        self.assertEqual(status["status_state"], "failure")
        self.assertEqual(len(self.workflow_calls()), 2)

    def test_auto_recheck_after_ignore_reports_failure_on_the_same_head(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        self.assertEqual(self.open_pr("--workflow", extra_env=environment)[0].returncode, 2)
        run = self.fixture.latest()
        bug = json.loads((run / "workflow/ci-bugs.json").read_text())["bugs"][0]["id"]
        ignored, _, output = self.ignore_comment(environment, bug)
        self.assertEqual(ignored.returncode, 0, ignored.stderr)
        self.assertIn("status_state=success", output)
        (self.source / "other.txt").write_text("different target\n")
        self.fixture.commit("Update target")
        self.control("report", REPRODUCED.replace("lease.renew:stale", "lease.retry"))
        outputs = self.fixture.work / "fresh-status"
        failed, _ = self.open_pr("--workflow", extra_env={**environment, "GITHUB_OUTPUT": str(outputs)})
        self.assertEqual(failed.returncode, 2, failed.stderr)
        status = self.status(outputs)
        self.assertEqual(status["status_sha"], self.fixture.git("rev-parse", "feature"))
        self.assertEqual(status["status_state"], "failure")
        self.assertEqual(status["status_base"], self.fixture.git("rev-parse", "trunk"))
        ignored_time = re.search(r"^status_time=(\d+)$", output, re.MULTILINE)
        assert ignored_time is not None
        self.assertGreater(int(status["status_time"]), int(ignored_time[1]))

    def test_ignore_rejects_stale_feedback_and_preserves_other_findings_and_review_notes(self) -> None:
        environment = self.workflow()
        self.manual()
        report = json.loads(REPRODUCED)
        report["bugs"].append(dict(report["bugs"][0], key="lease.retry", title="Second issue"))
        self.control("report", json.dumps(report))
        self.control("review", "yes")
        self.prepare_pr()
        failed, _, checked = self.comment("--workflow", extra_env=environment)
        self.assertEqual(failed.returncode, 2, failed.stderr)
        path = self.fixture.latest() / "workflow/ci-bugs.json"
        before = path.read_text()
        first, second = [b["id"] for b in json.loads(before)["bugs"]]
        for change in ({"head": "trunk"}, {"base": "feature"}, {"created": "2020-01-01T00:00:00Z"}, {"number": 9}):
            rejected, _, output = self.ignore_comment(environment, first, **change)
            self.assertNotEqual(rejected.returncode, 0, change)
            self.assertEqual(output, "", change)
            self.assertEqual(path.read_text(), before)
        result, _, output = self.ignore_comment(environment, first)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("status_state=failure", output)
        ignored = re.search(r"^status_time=(\d+)$", output, re.MULTILINE)
        assert ignored is not None
        self.assertLess(int(checked["status_time"]), int(ignored[1]))
        self.assertIn(second, output)
        result, _, output = self.ignore_comment(environment, second)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status_description=WARNING", output)
        self.assertIn("### Specular CI: Warning", output)
        self.push_to_feature("Later change\n")
        self.assertEqual(self.unrequested_status()["status_state"], "success")
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_retry_ignore_after_workflow_saved_the_decision(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        self.assertEqual(self.open_pr("--workflow", extra_env=environment)[0].returncode, 2)
        run = self.fixture.latest()
        path = run / "workflow/ci-bugs.json"
        bug = json.loads(path.read_text())["bugs"][0]["id"]
        state = run / "workflow/run.json"
        reviewed = state.read_text()
        changed = json.loads(reviewed)
        changed["ci"]["attempt"] = "new-attempt"
        state.write_text(json.dumps(changed))
        stale, _, output = self.ignore_comment(environment, bug)
        self.assertNotEqual(stale.returncode, 0)
        self.assertEqual(output, "")
        self.assertEqual(json.loads(path.read_text())["verdict"], "FAIL")
        state.write_text(reviewed)
        # Stop the outer report export after the workflow's journal and run.json have been saved.
        work = next(run.glob("*/.specular-output"))
        blocker = work / "ci-report.md.tmp"
        blocker.mkdir()
        interrupted, _, output = self.ignore_comment(environment, bug)
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertEqual(output, "")
        self.assertEqual(json.loads(path.read_text())["verdict"], "PASS")
        check = json.loads(state.read_text())["ci"]["check"]
        blocker.rmdir()
        wrong, _, output = self.ignore_comment(environment, bug, reason="Unrelated request")
        self.assertNotEqual(wrong.returncode, 0)
        self.assertEqual(output, "")
        retried, _, output = self.ignore_comment(environment, bug)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertIn(f"Ignored `{bug}`", output)
        self.assertEqual(json.loads(state.read_text())["ci"]["check"], check)
        self.assertEqual((work / "ci-report.md").read_text().count(f"Ignored {bug} by dev"), 1)
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_ignore_requires_completion_and_uses_the_resumed_attempt(self) -> None:
        environment = self.workflow()
        self.control("steps", "3")
        self.control("report", REPRODUCED)
        self.write_config("trigger:\n  mode: manual\ncost_limit_usd:\n  per_run: 1.5\n")
        self.prepare_pr()
        stopped, _, _ = self.comment("--workflow", extra_env=environment)
        self.assertEqual(stopped.returncode, 3, stopped.stderr)
        run = self.fixture.latest()
        refused, _, output = self.ignore_comment(environment, "BUG-0000000000000000")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(output, "")
        resumed, _ = self.resume_workflow(run, "--cost-limit=10")
        self.assertEqual(resumed.returncode, 2, resumed.stderr)
        bug = json.loads((run / "workflow/ci-bugs.json").read_text())["bugs"][0]["id"]
        accepted, _, output = self.ignore_comment(environment, bug)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("status_description=PASS", output)
        self.assertEqual(len(self.workflow_calls()), 2)

    def test_workflow_pr_back_at_an_earlier_tree_is_checked_again(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        first, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.control("report", REPRODUCED)
        self.pr_push("Broken PR change\n")
        broken, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(broken.returncode, 2, broken.stdout + broken.stderr)
        # Back to the first tree: its PASS is from before the failure, which the bug history keeps.
        self.control("report", '{"bugs": []}')
        self.pr_push("PR change\n")
        reverted, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(reverted.returncode, 2, reverted.stdout + reverted.stderr)
        self.assertIn("| candidate checked | FAIL |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 3)
        again, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(again.returncode, 2, again.stdout + again.stderr)
        self.assertIn("reused candidate result", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 3)

    def test_workflow_pr_does_not_reuse_the_result_of_another_pr_with_the_same_tree(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        checked, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        # The bug history does not count a report of another unmerged PR.
        self.control("report", REPRODUCED)
        other, reports = self.open_pr("--workflow", number=8, extra_env=environment)
        self.assertEqual(other.returncode, 2, other.stdout + other.stderr)
        self.assertIn("| candidate checked | FAIL |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 2)

    def test_workflow_pr_on_a_target_ahead_of_the_model_is_reused_after_the_merge(self) -> None:
        environment = self.workflow()
        previous = (self.ci / "current").resolve()
        model = self.tree("trunk")
        self.control("incomplete")
        self.fixture.change_source("Branch change\n")
        branch, _ = self.workflow_push(environment)
        self.assertEqual(branch.returncode, 1, branch.stdout + branch.stderr)
        self.assertEqual((self.ci / "current").resolve(), previous)
        self.control("incomplete", None)
        # The PR targets the branch change, but the model is still the one before it.
        self.prepare_pr()
        checked, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn("| candidate checked | PASS |", self.summary_row(reports))
        started = self.workflow_history()[-1]
        self.assertEqual((started["base"], started["pr-base"]), (model, self.tree("trunk")))
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=7")
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertIn("| inherited PR result | PASS |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 2)

    def land_other_change_on_the_target(self, environment: dict[str, str]) -> None:
        """Another change lands on the target after the PR check; the branch checks it without findings."""
        self.control("report", '{"bugs": []}')
        (self.source / "other.txt").write_text("Other change\n")
        self.fixture.commit("Other change")
        other, reports = self.workflow_push(environment)
        self.assertEqual(other.returncode, 0, other.stdout + other.stderr)
        self.assertIn("| checked | PASS |", self.summary_row(reports))

    def test_workflow_bug_reported_on_a_pr_stays_known_after_the_target_moved(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        reported, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(reported.returncode, 2, reported.stdout + reported.stderr)
        self.assertIn("| candidate checked | FAIL |", self.summary_row(reports))
        self.land_other_change_on_the_target(environment)
        # The merged tree differs from the PR's checked tree, and the check of the merged code finds the same bug.
        self.control("report", REPRODUCED)
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=7")
        # The merge of PR 7 is recorded with the base and tree of its check.
        pr_check, *_, merge, branch_check = self.workflow_history()
        self.assertEqual(merge["command"], "record-merge")
        self.assertEqual(
            (merge["pr"], merge["base"], merge["pr-revision"]), ("7", pr_check["base"], pr_check["revision"])
        )
        self.assertEqual(branch_check["command"], "update")
        # The PR reported the bug before the merge, so the branch shows it as a known bug, not a new failure.
        self.assertIn("| checked | WARNING |", self.summary_row(reports))
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)

    def test_workflow_bug_ignored_on_a_pr_is_known_after_the_target_moved(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        reported, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(reported.returncode, 2, reported.stdout + reported.stderr)
        run = self.fixture.latest() / "workflow"
        bug = json.loads((run / "ci-bugs.json").read_text())["bugs"][0]["id"]
        ignored = subprocess.run(
            [
                sys.executable,
                str(update_workflow.WORKFLOW / "run.py"),
                "ignore",
                str(run),
                bug,
                "--actor=alice",
                "--reason=Expected behavior",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(ignored.returncode, 0, ignored.stdout + ignored.stderr)
        self.land_other_change_on_the_target(environment)
        self.control("report", REPRODUCED)
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=7")
        # The bug was ignored on the PR, so it does not fail the branch as a new bug. The decision was about the
        # PR's files, so the branch still shows the bug as known.
        self.assertIn("| checked | WARNING |", self.summary_row(reports))
        self.assertNotIn("| FAIL |", self.summary_row(reports))
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)

    def test_workflow_bug_reported_on_a_pr_is_known_when_the_merge_is_checked_with_another_model(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        reported, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(reported.returncode, 2, reported.stdout + reported.stderr)
        # The merged tree is the PR's checked tree, but the branch cannot reuse a check by another model.
        self.control("report", REPRODUCED)
        self.squash()
        head = self.fixture.git("rev-parse", "HEAD")
        merged, reports = self.event(
            "push",
            {"ref": "refs/heads/trunk", "after": head},
            "--workflow",
            "--merged-pr=7",
            model="different-model",
            extra_env=environment,
        )
        pr_check, merge, branch_check = self.workflow_history()
        self.assertEqual(merge["command"], "record-merge")
        self.assertEqual((merge["pr"], merge["pr-revision"]), ("7", pr_check["revision"]))
        self.assertEqual(branch_check["command"], "update")
        self.assertIn("| checked | WARNING |", self.summary_row(reports))
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)

    def test_workflow_merge_finds_a_pr_check_published_after_its_job_failed(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        reported, _ = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(reported.returncode, 2, reported.stdout + reported.stderr)
        # As if the job failed after the check published its result: the PR's record has only what was checked.
        latest = self.ci / ".github-ci/prs/7.json"
        started = {key: json.loads(latest.read_text())[key] for key in ("tree", "head", "base")}
        latest.write_text(json.dumps(started))
        again, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(again.returncode, 2, again.stdout + again.stderr)
        self.assertIn("reused candidate result", self.summary_row(reports))
        self.land_other_change_on_the_target(environment)
        self.control("report", REPRODUCED)
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=7")
        self.assertEqual(self.workflow_history()[-2]["command"], "record-merge")
        self.assertIn("| checked | WARNING |", self.summary_row(reports))
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)

    def test_workflow_merge_uses_the_merged_pr_not_another_pr_with_the_same_tree(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        failed, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        self.assertIn("| candidate checked | FAIL |", self.summary_row(reports))
        # PR 8 has the same files and passes.
        self.control("report", '{"bugs": []}')
        passed, reports = self.open_pr("--workflow", number=8, extra_env=environment)
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        self.assertIn("| candidate checked | PASS |", self.summary_row(reports))
        # PR 7 merges.
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=7")
        self.assertEqual(self.workflow_history()[-1]["command"], "record-merge")
        self.assertEqual(self.workflow_history()[-1]["pr"], "7")
        self.assertIn("| inherited PR result | FAIL |", self.summary_row(reports))
        self.assertEqual(merged.returncode, 2, merged.stdout + merged.stderr)

    def test_workflow_incomplete_result_keeps_the_model_and_offers_no_resume(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.control("incomplete")
        previous = (self.ci / "current").resolve()
        self.fixture.change_source("one\n")
        result, reports = self.workflow_push(environment)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("update workflow result is INCOMPLETE", result.stdout + result.stderr)
        self.assertIn("| incomplete (error) |", self.summary_row(reports))
        self.assertEqual((self.ci / "current").resolve(), previous)
        self.assertIsNone(json.loads((self.fixture.latest() / "ci-result.json").read_text())["resume"])

    def test_workflow_does_not_run_a_merge_queue_group_without_a_checked_pr(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        base = self.fixture.git("rev-parse", "trunk")
        head = self.fixture.git("rev-parse", "feature")
        group = self.fixture.git("commit-tree", f"{head}^{{tree}}", "-p", base, "-p", head, "-m", "merge group")
        self.fixture.git("update-ref", "refs/heads/queue", group)
        result, reports = self.event(
            "merge_group",
            {"action": "checks_requested", "merge_group": {"base_ref": "refs/heads/trunk", "head_sha": group}},
            "--workflow",
            extra_env=environment,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| not run: the update workflow does not check merge queue groups |", self.summary(reports))
        self.assertEqual(self.workflow_calls(), [])

    def test_manual_mode_checks_a_requested_pr_with_the_workflow(self) -> None:
        environment = self.workflow()
        model_source = self.tree("trunk")
        # The configuration commit is not checked, so the target is ahead of the model.
        self.manual("  ignore_paths:\n    - .specular/**\n")
        self.prepare_pr()
        outputs = self.fixture.work / "outputs-unrequested"
        opened, _ = self.open_pr("--workflow", extra_env={**environment, "GITHUB_OUTPUT": str(outputs)})
        self.assertEqual(opened.returncode, 0, opened.stdout + opened.stderr)
        status = self.status(outputs)
        self.assertEqual(status["status_description"], "not run: comment /specular run to check")
        self.assertEqual(self.workflow_calls(), [])
        checked, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(status["status_state"], "success")
        self.assertEqual(len(self.workflow_calls()), 1)
        # The workflow keeps a requested check's findings apart, as for any PR check.
        started = self.workflow_history()[0]
        self.assertEqual(
            {key: started[key] for key in ("command", "base", "pr", "pr-base")},
            {"command": "update", "base": model_source, "pr": "7", "pr-base": self.tree("trunk")},
        )
        self.squash()
        pushed, reports = self.workflow_push(environment, "--merged-pr=7")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertIn("| inherited PR result | PASS |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_manual_mode_merge_of_an_unchecked_head_is_recorded_with_the_last_check(self) -> None:
        environment = self.workflow()
        self.manual("  ignore_paths:\n    - .specular/**\n")
        self.control("report", REPRODUCED)
        self.prepare_pr()
        checked, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 2, checked.stdout + checked.stderr)
        pr_check = self.workflow_history()[-1]
        # The author pushes again, nobody asks for a check, and the PR merges.
        self.push_to_feature("Unchecked PR change\n")
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=7")
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertIn("| not run: manual mode |", self.summary_row(reports))
        merge = self.workflow_history()[-1]
        self.assertEqual(
            (merge["command"], merge["pr"], merge["pr-revision"]), ("record-merge", "7", pr_check["revision"])
        )
        # The next check of the branch finds the bug again and shows it as known.
        dispatched, reports = self.event("workflow_dispatch", {}, "--workflow", extra_env=environment)
        self.assertEqual(dispatched.returncode, 0, dispatched.stdout + dispatched.stderr)
        self.assertIn("| checked | WARNING |", self.summary_row(reports))

    def test_workflow_bug_reported_on_a_pr_stays_known_when_its_next_check_did_not_finish(self) -> None:
        # A workflow that fails, a required check that fails, a TLC review with no valid result.
        for stop, code in (("fail", 1), ("incomplete", 1), ("tlc-timeout", 2)):
            with self.subTest(stop=stop):
                self.setUp()
                environment = self.workflow()
                self.control("report", REPRODUCED)
                self.prepare_pr()
                reported, reports = self.open_pr("--workflow", extra_env=environment)
                self.assertEqual(reported.returncode, 2, reported.stdout + reported.stderr)
                self.assertIn("| candidate checked | FAIL |", self.summary_row(reports))
                # The author pushes again, and the check of that push does not finish.
                self.push_to_feature("Second PR change\n")
                self.control(stop)
                stopped, _ = self.open_pr("--workflow", extra_env=environment)
                self.assertEqual(stopped.returncode, code, stopped.stdout + stopped.stderr)
                self.control(stop, None)
                # The PR merges, and the check of the merged code finds the bug the PR's first check reported.
                self.squash()
                merged, reports = self.workflow_push(environment, "--merged-pr=7")
                self.assertIn("| checked | WARNING |", self.summary_row(reports))
                self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)

    def test_merged_pr_option_needs_a_push_event(self) -> None:
        self.prepare_pr()
        result, reports = self.open_pr("--merged-pr=7")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--merged-pr needs a push event and a PR number", self.summary(reports))
        self.assertEqual(self.calls(), 0)

    def test_asking_again_after_a_cost_limit_points_to_the_resume_instead_of_starting_over(self) -> None:
        environment = self.workflow()
        self.control("steps", "3")
        self.write_config("trigger:\n  mode: manual\ncost_limit_usd:\n  per_run: 1.5\n")
        self.prepare_pr()
        stopped, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual((stopped.returncode, status["status_state"]), (3, "error"), stopped.stdout + stopped.stderr)
        run = self.fixture.latest()
        again, reports, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(again.returncode, 3, again.stdout + again.stderr)
        self.assertEqual(len(self.workflow_calls()), 1)
        self.assertEqual(status["status_state"], "error")
        self.assertIn(f"resume run {run.name} with Run workflow", status["status_description"])
        self.assertIn(
            "The check stopped: it reached the cost limit of a check. It can be resumed. The Actions run shows",
            self.outputs(self.last_outputs)["comment_result"],
        )
        resumed, _ = self.resume_workflow(run, "--cost-limit=10")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        reused, reports, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual((reused.returncode, status["status_state"]), (0, "success"), reused.stdout + reused.stderr)
        self.assertIn("reused candidate result", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 2)

    def test_asking_again_continues_a_check_of_the_workflow_however_it_stopped(self) -> None:
        environment = self.workflow()
        running = self.fill_disk_during_a_check()
        self.manual()
        self.prepare_pr()
        self.control("hang")
        full, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual((full.returncode, status["status_state"]), (83, "error"), full.stdout + full.stderr)
        run = self.fixture.latest()
        hint = " Comment `/specular run` to continue it, or"
        reason = "The check stopped: the runner's disk is almost full."
        for shown in (self.shown("comment"), self.outputs(self.last_outputs)["comment_result"]):
            self.assertIn(reason + hint, shown)
        # Below a later commit, it would ask for a check of that one.
        self.assertIn(reason, self.shown("comment_later"))
        self.assertNotIn(hint, self.shown("comment_later"))
        running.unlink()
        self.control("hang", None)
        self.control("fail")
        failed, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual((failed.returncode, status["status_state"]), (1, "error"), failed.stdout + failed.stderr)
        self.assertIn("The check stopped on an error." + hint, self.shown("comment"))
        self.control("fail", None)
        finished, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertEqual(
            status["status_description"], "PASS: resumed (requested by @dev; also covers 1 unchecked commit on trunk)"
        )
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update", "resume", "resume"])
        self.assertEqual(self.fixture.latest(), run)

    def test_asking_again_continues_a_canceled_or_killed_check_of_the_workflow(self) -> None:
        environment = self.workflow()
        pid = self.fixture.work / "workflow/pid"
        self.manual()
        self.prepare_pr()
        self.control("hang")
        self.comment("--workflow", extra_env=environment, signal_on=pid, crash=True)
        run = self.fixture.latest()
        self.assertFalse(self.last_outputs.exists() or (run / "ci-result.json").exists())
        pid.unlink()
        _, _, status = self.comment("--workflow", extra_env=environment, signal_on=pid)
        self.assertEqual(status["status_state"], "error")
        self.assertIn("The check was interrupted. Comment `/specular run` to continue it, or", self.shown("comment"))
        self.control("hang", None)
        finished, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertTrue(status["status_description"].startswith("PASS: resumed (requested by @dev"), status)
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update", "resume", "resume"])
        self.assertEqual(self.fixture.latest(), run)

    def test_asking_again_starts_over_if_a_killed_check_saved_nothing(self) -> None:
        environment = self.workflow()
        self.manual()
        self.prepare_pr()
        self.control("hang")
        self.comment("--workflow", extra_env=environment, signal_on=self.fixture.work / "workflow/pid", crash=True)
        (self.fixture.latest() / "workflow/run.json").unlink()  # As if it was killed before its first step.
        self.control("hang", None)
        checked, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertTrue(status["status_description"].startswith("PASS: candidate checked"), status)
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update", "update"])

    def test_asking_again_starts_over_if_the_stopped_run_was_deleted(self) -> None:
        environment = self.workflow()
        self.control("steps", "3")
        self.write_config("trigger:\n  mode: manual\ncost_limit_usd:\n  per_run: 1.5\n")
        self.prepare_pr()
        for stop in ("fail", None):
            if stop is not None:
                self.control(stop)
            stopped, _, _ = self.comment("--workflow", extra_env=environment)
            self.assertEqual(stopped.returncode, 1 if stop else 3, stopped.stdout + stopped.stderr)
            shutil.rmtree(self.fixture.latest())
            if stop is not None:
                self.control(stop, None)
        self.control("steps", "1")
        checked, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertTrue(status["status_description"].startswith("PASS: candidate checked"), status)
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update"] * 3)

    def rerun_job(self, environment: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], Path]:
        """Re-run the job of a PR event in Actions; the summary is in `shown("comment")`."""
        self.last_outputs = self.fixture.work / f"output-{secrets.token_hex(4)}"
        extra = {**environment, "GITHUB_RUN_ATTEMPT": "2", "GITHUB_OUTPUT": str(self.last_outputs)}
        return self.open_pr("--workflow", extra_env=extra)

    def test_rerunning_the_job_continues_a_stopped_check(self) -> None:
        environment = self.workflow()
        self.control("fail")
        self.prepare_pr()
        hint = (
            "The check stopped on an error. Re-run the `check` job to continue it, or to start a new check if the"
            " target branch or the CI settings have changed."
        )
        self.assertIn(hint, self.commented("--workflow", extra_env=environment))
        self.assertNotIn("Re-run", self.shown("comment_later"))
        run = self.fixture.latest()
        self.control("fail", None)
        # Another event of the same code does not pay again, only a re-run does.
        again, reports = self.open_pr("--workflow", action="reopened", extra_env=environment)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn("| already attempted (incomplete) |", self.summary_row(reports))
        self.assertIn("Re-run this job to continue the check", self.summary(reports))
        finished, reports = self.rerun_job(environment)
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("| resumed | PASS |", self.summary_row(reports))
        self.assertEqual(self.outputs(self.last_outputs)["status_state"], "success")
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update", "resume"])
        self.assertEqual(self.fixture.latest(), run)
        # A finished check is reused.
        reused, reports = self.rerun_job(environment)
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertEqual(len(self.workflow_calls()), 2)

    def test_rerunning_the_job_starts_over_if_the_check_cannot_be_resumed(self) -> None:
        environment = self.workflow()
        self.control("incomplete")
        self.prepare_pr()
        shown = self.commented("--workflow", extra_env=environment)
        self.assertIn("It cannot be resumed. Re-run the `check` job to start over, at the cost of a new check.", shown)
        self.control("incomplete", None)
        checked, reports = self.rerun_job(environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn("| candidate checked | PASS |", self.summary_row(reports))
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update", "update"])

    def test_rerunning_the_job_keeps_a_failure(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.prepare_pr()
        self.open_pr("--workflow", extra_env=environment)
        again, _ = self.rerun_job(environment)
        self.assertEqual(again.returncode, 2, again.stdout + again.stderr)
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_rerunning_the_job_after_ignoring_a_finding_starts_no_check(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.control("tlc-timeout")
        self.prepare_pr()
        self.commented("--workflow", extra_env=environment)
        bug = json.loads((self.fixture.latest() / "workflow/ci-bugs.json").read_text())["bugs"][0]["id"]
        self.ignore_comment(environment, bug)
        again, reports = self.rerun_job(environment)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn("| already attempted (incomplete) |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_rerunning_the_job_starts_a_new_check_if_the_target_branch_changed(self) -> None:
        environment = self.workflow()
        self.control("fail")
        self.prepare_pr()
        self.open_pr("--workflow", extra_env=environment)
        self.control("fail", None)
        (self.source / "other.txt").write_text("Another change\n")
        self.fixture.commit("target moved")
        checked, _ = self.rerun_job(environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update", "update"])

    def test_rerunning_the_job_after_a_cost_limit_points_to_the_resume(self) -> None:
        environment, _ = self.stop_at_limit()
        run = self.fixture.latest()
        again, reports = self.rerun_job(environment)
        self.assertEqual(again.returncode, 3, again.stdout + again.stderr)
        self.assertIn(f"resume run {run.name} with Run workflow", self.summary_row(reports))
        self.assertNotIn("Re-run", self.summary(reports) + self.shown("comment"))
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_rerunning_an_old_job_does_not_check_an_old_commit(self) -> None:
        environment = self.workflow()
        self.control("fail")
        self.prepare_pr()
        old = self.fixture.git("rev-parse", "feature")
        self.open_pr("--workflow", extra_env=environment)
        self.control("fail", None)
        self.push_to_feature("Second PR change\n")
        again, reports = self.open_pr("--workflow", head=old, extra_env={**environment, "GITHUB_RUN_ATTEMPT": "2"})
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("| not run: a newer commit is on the PR |", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_rerunning_the_job_in_manual_mode_starts_no_check(self) -> None:
        environment = self.workflow()
        self.manual()
        self.prepare_pr()
        self.control("fail")
        self.comment("--workflow", extra_env=environment)
        self.control("fail", None)
        self.rerun_job(environment)
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_a_deleted_run_offers_no_resume(self) -> None:
        environment = self.workflow()
        self.control("fail")
        self.prepare_pr()
        self.open_pr("--workflow", extra_env=environment)
        shutil.rmtree(self.fixture.latest())
        again, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn("| already attempted (incomplete) |", self.summary_row(reports))
        self.assertNotIn("--run-id=", self.summary(reports))

    def test_asking_again_starts_over_if_another_check_of_the_pr_replaced_the_stopped_one(self) -> None:
        environment = self.workflow()
        self.manual()
        self.prepare_pr()
        self.control("fail")
        for model in ("fixture-model", "other"):
            self.comment("--workflow", extra_env=environment, model=model)
        self.control("fail", None)
        checked, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertTrue(status["status_description"].startswith("PASS: candidate checked"), status)
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update"] * 3)

    def check_continued_feedback(self, environment: dict[str, str]) -> None:
        """Continue a stopped check for a new head with the same files, and ignore the bug that it finds."""
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.git("commit", "-q", "--allow-empty", "-m", "Same files")
        self.fixture.git("checkout", "-q", "trunk")
        self.control("report", REPRODUCED)
        failed, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        self.assertTrue(status["status_description"].startswith("FAIL: resumed"), status)
        bug = json.loads((self.fixture.latest() / "workflow/ci-bugs.json").read_text())["bugs"][0]["id"]
        ignored, _, output = self.ignore_comment(environment, bug)
        self.assertEqual(ignored.returncode, 0, ignored.stdout + ignored.stderr)
        self.assertIn("status_description=PASS: ignored", output)
        self.assertEqual([call.split()[0] for call in self.workflow_calls()], ["update", "resume"])

    def test_findings_of_a_continued_check_can_be_ignored(self) -> None:
        environment = self.workflow()
        self.manual()
        self.prepare_pr()
        self.control("fail")
        self.comment("--workflow", extra_env=environment)
        self.control("fail", None)
        self.check_continued_feedback(environment)

    def test_findings_of_a_continued_check_that_was_killed_can_be_ignored(self) -> None:
        environment = self.workflow()
        self.manual()
        self.prepare_pr()
        self.control("hang")
        self.comment("--workflow", extra_env=environment, signal_on=self.fixture.work / "workflow/pid", crash=True)
        self.control("hang", None)
        self.check_continued_feedback(environment)

    def test_ignoring_a_finding_updates_the_summary_in_manual_mode(self) -> None:
        environment = self.workflow()
        bug = self.reported_manual_bug(environment)
        checked = self.shown("comment")
        covered = next(line for line in checked.splitlines() if line.startswith("The check merged it into "))
        _, _, output = self.ignore_comment(environment, bug)
        self.assertIn("### Specular CI: Passed\n", output)
        self.assertIn(
            f"Ignored `{bug}`. The report records who dismissed it and why.\n\n{covered}\n\n"
            "This check: 1m 0s, $1.00, reused at no new cost.",
            output,
        )
        self.assertIn("Commit LATER_HEAD has not been checked.", output)
        self.push_to_feature("Later change\n")
        later = self.commented("--workflow", extra_env=environment)
        self.assertTrue(later.startswith("### Specular CI: Not run\n"), later)
        self.assertIn(f"#### Last check: Passed\n\nChecked commit: {self.fixture.git('rev-parse', 'feature^')}", later)

    def test_a_killed_check_shows_how_to_resume_it(self) -> None:
        environment = self.workflow()
        self.control("hang")
        self.prepare_pr()
        self.open_pr("--workflow", extra_env=environment, signal_on=self.fixture.work / "workflow/pid", crash=True)
        run = self.fixture.latest()
        again, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn(f"| already attempted (incomplete) (interrupted) | - | {run.name} |", self.summary_row(reports))
        self.assertIn(f"<code>specular run --ci-dir={self.ci} --run-id={run.name}</code>", self.summary(reports))
        self.assertEqual(len(self.workflow_calls()), 1)

    def test_manual_mode_workflow_fail_fails_the_pr_status(self) -> None:
        environment = self.workflow()
        self.control("report", REPRODUCED)
        self.manual()
        self.prepare_pr()
        checked, _, status = self.comment("--workflow", extra_env=environment)
        self.assertEqual(checked.returncode, 2, checked.stdout + checked.stderr)
        self.assertEqual(status["status_state"], "failure")
        self.assertTrue(status["status_description"].startswith("FAIL"), status)

    def control(self, name: str, text: str | None = "") -> None:
        path = self.fixture.work / "workflow" / name
        if text is None:
            path.unlink()
        else:
            path.write_text(text)

    def summary_row(self, reports: Path) -> str:
        return next(
            line
            for line in (reports / "summary.md").read_text().splitlines()
            if line.startswith("| ") and "Result" not in line
        )

    def stop_at_limit(self, limit: str = "1.5") -> tuple[dict[str, str], Path]:
        """Stop the check of a PR of three steps after the second step.

        The configuration commits on trunk are not checked, so the model stays behind the PR's target.
        """
        environment = self.workflow()
        self.control("steps", "3")
        self.write_config(f"trigger:\n  mode: auto\ncost_limit_usd:\n  per_run: {limit}\n")
        self.fixture.git("checkout", "-qb", "feature")
        self.write_config("trigger:\n  mode: auto\ncost_limit_usd:\n  per_run: 1000\n")
        self.fixture.change_source("PR change\n")
        self.fixture.git("checkout", "-q", "trunk")
        previous = (self.ci / "current").resolve()
        result, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.assertEqual((self.ci / "current").resolve(), previous)
        return environment, reports

    def resume_workflow(self, run: Path, *options: str) -> tuple[subprocess.CompletedProcess[str], Path]:
        script = str(self.fixture.work / "workflow/run.py")
        return self.event(
            "workflow_dispatch",
            {},
            f"--resume-run-id={run.name}",
            *options,
            model=None,
            extra_env={"SPECULAR_WORKFLOW_RUN": script, "SPECULAR_MODEL": "new-model"},
        )

    def test_check_stops_at_the_cost_limit_of_the_target_branch_and_resumes(self) -> None:
        environment, reports = self.stop_at_limit()
        started = "update --agent=fake --model=fixture-model --effort=high --cost-limit=1.5"
        self.assertEqual(self.workflow_calls(), [started])
        run = self.fixture.latest()
        self.assertRegex(
            self.summary_row(reports), r"\| incomplete \(cost_limit: reached\) \| - \| [^|]+ \| 2m 0s, \$2\.00 \|$"
        )
        summary = (reports / "summary.md").read_text()
        command = f"specular run --ci-dir={self.ci} --run-id={run.name} --cost-limit=USD"
        self.assertIn(f"<code>{command}</code>", summary)
        self.assertIn("Enter a higher limit in **Cost limit**, or `none`.", summary)
        record = json.loads((run / "ci-result.json").read_text())
        self.assertEqual(
            {key: record[key] for key in ("complete", "candidate", "exit_code", "failure", "reason", "resume")},
            {
                "complete": False,
                "candidate": True,
                "exit_code": 3,
                "failure": "cost_limit",
                "reason": "reached",
                "resume": command,
            },
        )

        again, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn("already attempted (incomplete) (cost_limit: reached)", self.summary_row(reports))
        self.assertEqual(self.workflow_calls(), [started])
        stopped, reports = self.resume_workflow(run)
        self.assertEqual(stopped.returncode, 3, stopped.stdout + stopped.stderr)
        self.assertIn("$2.00", self.summary_row(reports))

        resumed, reports = self.resume_workflow(run, "--cost-limit=10")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertRegex(self.summary_row(reports), r"\| resumed \| PASS \| [^|]+ \| 3m 0s, \$3\.00 \|$")
        self.assertEqual(self.workflow_calls(), [started, "resume --cost-limit=1.5", "resume --cost-limit=10.0"])
        # The workflow keeps the check's place in the bug history; a resume does not pass it again.
        self.assertEqual([entry["command"] for entry in self.workflow_history()], ["update"])
        reused, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("reused candidate result", self.summary_row(reports))
        self.assertEqual(len(self.workflow_calls()), 3)

        finished, _ = self.resume_workflow(run)
        self.assertEqual(finished.returncode, 1)
        self.assertIn("is already complete", finished.stderr)
        repeated = self.fixture.run_ci(f"--run-id={run.name}")
        self.assertEqual(repeated.returncode, 1)
        self.assertIn("no unfinished agent conversation", repeated.stderr)
        self.assertEqual(len(self.workflow_calls()), 3)

    def test_branch_check_resumes_on_the_runner_after_its_limit(self) -> None:
        environment = self.workflow()
        self.control("steps", "2")
        self.write_config("trigger:\n  mode: auto\ncost_limit_usd:\n  per_run: 1\n")
        self.fixture.change_source("one\n")
        head = self.fixture.git("rev-parse", "HEAD")
        event = {"ref": "refs/heads/trunk", "after": head}
        result, _ = self.event("push", event, "--workflow", extra_env=environment)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        run = self.fixture.latest()
        with patch.dict(os.environ, environment):
            resumed = self.fixture.run_ci(f"--run-id={run.name}", "--cost-limit=none")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], head)
        result, reports = self.event("push", event, "--workflow", extra_env=environment)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("reused current result", self.summary_row(reports))

    def test_resume_with_its_own_cost_limit_does_not_report_the_default_of_no_limits(self) -> None:
        environment = self.workflow()
        self.control("steps", "2")
        self.write_config("trigger:\n  mode: auto\ncost_limit_usd:\n  per_run: 1\n")
        self.fixture.change_source("one\n")
        stopped, _ = self.push_workflow(environment)
        self.assertEqual(stopped.returncode, 3, stopped.stdout + stopped.stderr)
        run = self.fixture.latest()
        self.fixture.git("rm", "-q", ".specular/ci.yml")
        self.fixture.commit("Remove CI configuration")
        resumed, reports = self.resume_workflow(run, "--cost-limit=10")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertNotIn("the defaults apply", self.summary(reports))

    def push_workflow(self, environment: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], Path]:
        head = self.fixture.git("rev-parse", "HEAD")
        return self.event("push", {"ref": "refs/heads/trunk", "after": head}, "--workflow", extra_env=environment)

    def spend_earlier(self, run: Path) -> None:
        path = run / "workflow/run.json"
        state = json.loads(path.read_text())
        for turn in state["usage"].values():
            turn["started"] -= 400 * 24 * 3600
        path.write_text(json.dumps(state))

    def test_checks_stop_at_the_limit_of_a_week(self) -> None:
        environment = self.workflow()
        self.write_config("cost_limit_usd:\n  per_run: 5\n  per_week: 3\n")
        self.fixture.change_source("one\n")
        self.assertEqual(self.push_workflow(environment)[0].returncode, 0)
        self.control("steps", "3")
        self.fixture.change_source("two\n")
        stopped, reports = self.push_workflow(environment)
        self.assertEqual(stopped.returncode, 3, stopped.stdout + stopped.stderr)
        run = self.fixture.latest()
        self.assertRegex(
            self.summary_row(reports), r"\| incomplete \(cost_limit: per_week\) \| - \| [^|]+ \| 2m 0s, \$2"
        )
        summary = (reports / "summary.md").read_text()
        self.assertIn("raising `cost_limit_usd.per_week` in `.specular/ci.yml`", summary)
        self.assertNotIn("**Cost limit**", summary)
        again, reports = self.push_workflow(environment)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn("already attempted (incomplete) (cost_limit: per_week)", self.summary_row(reports))

        refused, reports = self.resume_workflow(run, "--cost-limit=none")
        self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
        self.assertIn("incomplete (cost_limit: per_week)", self.summary_row(reports))
        self.assertIn("2m 0s, $2.00", self.summary_row(reports))
        self.write_config("cost_limit_usd:\n  per_week: 4\n")
        resumed, reports = self.resume_workflow(run)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertIn("| resumed | PASS |", self.summary_row(reports))
        start = "update --agent=fake --model=fixture-model --effort=high --cost-limit="
        self.assertEqual(
            self.workflow_calls(), [start + "3.0", start + "2.0", "resume --cost-limit=2.0", "resume --cost-limit=3.0"]
        )

    def test_no_check_starts_while_the_limit_of_a_period_is_used_up(self) -> None:
        environment = self.workflow()
        self.write_config("cost_limit_usd:\n  per_year: 1\n")
        self.fixture.change_source("one\n")
        self.assertEqual(self.push_workflow(environment)[0].returncode, 0)
        first = self.fixture.latest()
        current = (self.ci / "current").resolve()
        reused, reports = self.push_workflow(environment)
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("reused current result", self.summary_row(reports))

        self.fixture.change_source("two\n")
        attempts = list((self.ci / ".github-ci/attempts").glob("*"))
        for _ in range(2):
            refused, reports = self.push_workflow(environment)
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertIn("| incomplete (cost_limit: per_year, not started) | - | - | - |", self.summary_row(reports))
            self.assertIn("When the next year starts", (reports / "summary.md").read_text())
        self.assertEqual(list((self.ci / ".github-ci/attempts").glob("*")), attempts)
        self.assertEqual((self.ci / "current").resolve(), current)
        self.assertEqual(len(self.workflow_calls()), 1)

        self.spend_earlier(first)
        started, _ = self.push_workflow(environment)
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertEqual(len(self.workflow_calls()), 2)

    def commented(self, *options: str, **kwargs: Any) -> str:
        """The summary that a PR event hands to the comment job, without its first line; empty if none."""
        self.last_outputs = self.fixture.work / f"output-{secrets.token_hex(4)}"
        kwargs["extra_env"] = {**kwargs.get("extra_env", {}), "GITHUB_OUTPUT": str(self.last_outputs)}
        self.open_pr(*options, **kwargs)
        return self.shown("comment")

    def shown(self, name: str) -> str:
        """A text of the summary from the last event, without the line that has its time; empty if none."""
        text = self.outputs(self.last_outputs).get(name)
        if text is None:
            return ""
        marker, _, body = text.partition("\n")
        self.assertRegex(marker, r"^<!-- specular-ci \d+ -->$")
        return body

    def test_a_request_gets_its_own_comment_and_updates_the_summary(self) -> None:
        environment = {**self.workflow(), "GITHUB_RUN_ID": "17"}
        model = self.fixture.git("rev-parse", "trunk")
        self.manual()
        self.prepare_pr()
        self.control("report", REPRODUCED)
        self.comment("--workflow", extra_env=environment)
        head, base = (self.fixture.git("rev-parse", name) for name in ("feature", "trunk"))
        start = (
            f"### Specular CI: Failed\n\nChecked commit: {head}\n\n"
            f"The check merged it into `trunk` at {base} and started from the model of {model},"
            " so it also covers 1 unchecked commit on `trunk`.\n\n"
        )
        (bug,) = json.loads((self.fixture.latest() / "workflow/ci-bugs.json").read_text())["bugs"]
        origin = "introduced by this PR or by a commit on the target branch that was not checked before"
        cost = "This check: 1m 0s, $1.00. All checks this month: $1.00."
        outputs = self.outputs(self.last_outputs)
        self.assertEqual(
            outputs["comment_result"],
            f"{start}**New bugs (1)**\n\n- `{bug['title']}` ({bug['id']}): {origin}. Test: `renew(2)`\n\n"
            f"With write access, comment `/specular ignore BUG-<id> <reason>` to dismiss a finding.\n\n{cost}",
        )
        self.assertEqual(self.shown("comment"), f"{start}- New bugs: 1\n\n{cost}")
        self.assertEqual(outputs["comment_run"], "17")

    def test_the_summary_follows_the_head_of_the_pr_in_manual_mode(self) -> None:
        environment = self.workflow()
        self.manual()
        self.prepare_pr()
        self.assertIn(
            "has not been checked. Comment `/specular run`", self.commented("--workflow", extra_env=environment)
        )
        self.assertNotIn("comment_run", self.outputs(self.last_outputs))
        self.control("report", REPRODUCED)
        self.comment("--workflow", extra_env={**environment, "GITHUB_RUN_ID": "17"})
        failed = self.fixture.git("rev-parse", "feature")
        during = self.shown("comment_later")
        last = during[during.index("#### Last check: Failed\n\nChecked commit: ") :]
        self.assertIn(f"Checked commit: {failed}\n\nThe check merged it into `trunk` at ", last)
        self.assertTrue(last.endswith("- New bugs: 1\n\nThis check: 1m 0s, $1.00."), last)
        ask = "Commit {} has not been checked. Comment `/specular run` to check it."
        counts = f" The failure of {failed} counts until a check passes."

        def summary() -> str:
            shown = self.commented("--workflow", extra_env={**environment, "GITHUB_RUN_ID": "18"})
            outputs = self.outputs(self.last_outputs)
            self.assertEqual((outputs["comment_run"], "comment_result" in outputs), ("17", False))
            return shown

        self.push_to_feature("PR change, second try\n")
        head = self.fixture.git("rev-parse", "feature")
        self.assertEqual(
            summary(), f"### Specular CI: Failed on an earlier commit\n\n{ask.format(head)}{counts}\n\n{last}"
        )
        self.assertEqual(during.replace("LATER_HEAD", head), summary())
        self.fixture.change_source("Conflicting branch change\n")
        self.assertEqual(
            summary(),
            f"### Specular CI: Failed on an earlier commit\n\nCommit {head} does not merge cleanly into the target"
            " branch, so it was not checked. Merge the target branch into the PR or rebase it first."
            f"{counts}\n\nConflicts in:\n\n- `logic.txt`\n\n{last}",
        )
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.git("merge", "-q", "-X", "ours", "--no-edit", "trunk")
        self.fixture.git("checkout", "-q", "trunk")
        self.assertIn(f"{ask.format(self.fixture.git('rev-parse', 'feature'))}{counts}\n\n{last}", summary())
        for action in ("reopened", "ready_for_review"):
            self.assertEqual(self.commented("--workflow", action=action, extra_env=environment), "")
        self.control("report", FIXED)
        self.comment("--workflow", extra_env={**environment, "GITHUB_RUN_ID": "17"})
        self.assertTrue(self.shown("comment").startswith("### Specular CI: Passed\n"), self.shown("comment"))
        self.push_to_feature("PR change, third try\n")
        head = self.fixture.git("rev-parse", "feature")
        shown = summary()
        self.assertTrue(
            shown.startswith(f"### Specular CI: Not run\n\n{ask.format(head)}\n\n#### Last check: Passed\n"), shown
        )
        self.assertEqual(len(self.workflow_calls()), 2)

    def test_a_requested_check_of_a_conflict_says_so(self) -> None:
        self.manual()
        self.prepare_pr()
        self.fixture.change_source("Conflicting branch change\n")
        self.comment(extra_env={"GITHUB_RUN_ID": "17"})
        outputs = self.outputs(self.last_outputs)
        self.assertTrue(outputs["comment_result"].startswith("### Specular CI: Not run\n"), outputs)
        self.assertTrue(outputs["comment_result"].endswith("Conflicts in:\n\n- `logic.txt`"), outputs)
        self.assertEqual((self.shown("comment"), outputs["comment_run"]), (outputs["comment_result"], "17"))

    def test_pr_comment_shows_the_result_bugs_and_cost(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        head, base = (self.fixture.git("rev-parse", name) for name in ("feature", "trunk"))
        self.assertEqual(
            self.commented("--workflow", extra_env=environment),
            f"### Specular CI: Passed\n\nChecked commit: {head}\n\n"
            f"The check merged it into `trunk` at {base} and started from the model of the same commit.\n\n"
            "This check: 1m 0s, $1.00. All checks this month: $1.00.",
        )
        self.assertNotIn("comment_result", self.outputs(self.last_outputs))
        bug = {"id": "BUG-7ce9ea1112f604ac", "title": "Stale lease", "reported_before": True}
        path = self.fixture.latest() / "workflow/ci-bugs.json"
        path.write_text(json.dumps({"version": 1, "bugs": [bug]}))
        shown = self.commented("--workflow", extra_env=environment)
        self.assertIn("**Reported before (1)**\n\n- BUG-7ce9ea1112f604ac: `Stale lease`\n", shown)
        self.assertIn("This check: 1m 0s, $1.00, reused at no new cost. All checks this month: $1.00.", shown)
        self.assertEqual(len(self.workflow_calls()), 1)
        path.write_text("{")
        output = self.fixture.work / "unused"
        result, _ = self.open_pr("--workflow", extra_env={**environment, "GITHUB_OUTPUT": str(output)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("could not write the PR comment", result.stderr)
        self.assertNotIn("comment<<", output.read_text())

    def test_pr_comment_shows_the_limit_of_the_month(self) -> None:
        environment = self.workflow()
        self.write_config("cost_limit_usd:\n  per_month: 5\n")
        self.prepare_pr()
        shown = self.commented("--workflow", extra_env=environment)
        self.assertIn("All checks this month: $1.00 of $5.00.", shown)

    def test_pr_comment_of_a_check_without_the_update_workflow(self) -> None:
        self.prepare_pr()
        shown = self.commented()
        self.assertTrue(shown.startswith("### Specular CI: Passed\n"), shown)
        self.assertNotIn("this month", shown)

    def test_pr_comment_of_a_stopped_and_a_resumed_check(self) -> None:
        environment, _ = self.stop_at_limit()
        stopped = self.commented("--workflow", extra_env=environment)
        self.assertIn("### Specular CI: Incomplete\n", stopped)
        self.assertIn("The check stopped: it reached the cost limit of a check. It can be resumed.", stopped)
        self.assertIn("This check: 2m 0s, $2.00, reused at no new cost.", stopped)
        self.resume_workflow(self.fixture.latest(), "--cost-limit=none")
        resumed = self.commented("--workflow", extra_env=environment)
        self.assertNotIn("Incomplete", resumed)
        self.assertIn("This check: 3m 0s, $3.00, reused at no new cost. All checks this month: $3.00.", resumed)

    def test_pr_comment_of_a_check_that_stopped_on_an_error(self) -> None:
        self.write_config("trigger: 1\n")
        self.prepare_pr()
        self.assertIn("The check stopped on an error. The Actions run shows what to do.", self.commented())

    def test_the_summary_follows_the_head_of_the_pr_in_auto_mode(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        self.control("report", REPRODUCED)
        checked = self.commented("--workflow", extra_env={**environment, "GITHUB_RUN_ID": "17"})
        self.assertIn("**New bugs (1)**", checked)
        body, _, month = checked.removeprefix("### Specular CI: Failed\n\n").rpartition(" All checks this month: ")
        self.assertEqual(month, "$1.00.")
        last = f"#### Last check: Failed\n\n{body}"
        self.assertEqual(
            self.shown("comment_later"),
            f"### Specular CI: Pending\n\nWaiting for the result of commit LATER_HEAD.\n\n{last}",
        )
        head = self.fixture.git("rev-parse", "feature")
        self.fixture.change_source("Conflicting branch change\n")
        conflict = (
            f"### Specular CI: Not run\n\nCommit {head} does not merge cleanly into the target branch, so it was"
            " not checked. Merge the target branch into the PR or rebase it first.\n\n"
            f"Conflicts in:\n\n- `logic.txt`\n\n{last}"
        )
        draft = f"### Specular CI: Not run\n\nCommit {head} was not checked because the PR is a draft.\n\n{last}"
        for shown, options in ((conflict, {}), (draft, {"draft": True}), (conflict, {})):
            self.assertEqual(self.commented("--workflow", extra_env=environment, **options), shown)
            self.assertEqual(self.outputs(self.last_outputs)["comment_run"], "17")
        self.fixture.git("checkout", "-q", "feature")
        self.fixture.git("merge", "-q", "-X", "ours", "--no-edit", "trunk")
        self.fixture.git("checkout", "-q", "trunk")
        resolved = self.commented("--workflow", extra_env=environment)
        self.assertTrue(resolved.startswith("### Specular CI: Failed\n"), resolved)
        self.assertNotIn("Last check", resolved)

    def test_pr_comment_of_a_conflict_without_an_earlier_check(self) -> None:
        self.prepare_pr()
        self.fixture.change_source("Conflicting branch change\n")
        conflict = self.commented(extra_env={"GITHUB_RUN_ID": "17"})
        self.assertTrue(conflict.startswith("### Specular CI: Not run\n"), conflict)
        self.assertTrue(conflict.endswith("- `logic.txt`"), conflict)
        self.assertEqual(self.outputs(self.last_outputs)["comment_run"], "17")

    def test_pr_comment_names_unchecked_commits_of_the_target(self) -> None:
        environment = self.workflow()
        self.control("incomplete")
        self.fixture.change_source("Branch change\n")
        self.workflow_push(environment)
        self.control("incomplete", None)
        self.prepare_pr()
        self.control("report", REPRODUCED)
        shown = self.commented("--workflow", extra_env=environment)
        self.assertIn("### Specular CI: Failed", shown)
        self.assertIn("introduced by this PR or by a commit on the target branch that was not checked before", shown)

    def test_an_event_without_a_check_starts_no_summary(self) -> None:
        self.write_config("trigger:\n  mode: auto\n  ignore_paths: ['docs/**']\n")
        self.pr_changing("docs/guide.txt")
        run = {"GITHUB_RUN_ID": "17"}
        self.assertIn("was not checked because the PR is a draft.", self.commented(draft=True, extra_env=run))
        self.assertEqual(self.outputs(self.last_outputs).keys(), {"comment"})
        shown = self.commented(extra_env=run)
        self.assertIn("was not checked because the PR only changes paths in `ignore_paths`.", shown)
        self.assertEqual(self.outputs(self.last_outputs).keys(), {"comment"})
        old = self.fixture.git("rev-parse", "feature")
        self.push_to_feature("PR change\n")
        self.assertEqual(self.commented(head=old, extra_env=run), "")
        output = self.fixture.work / "push-output"
        self.push(extra_env={"GITHUB_OUTPUT": str(output)})
        self.assertFalse(output.exists())

    def test_a_resume_reads_the_limits_again(self) -> None:
        self.stop_at_limit()
        run = self.fixture.latest()
        self.write_config("cost_limit_usd:\n  per_run: 2.5\n")
        self.assertEqual(self.resume_workflow(run)[0].returncode, 0)
        self.assertEqual(self.workflow_calls()[1:], ["resume --cost-limit=2.5"])

    def test_a_resume_after_the_limits_were_removed(self) -> None:
        self.stop_at_limit()
        self.write_config("trigger:\n  mode: auto\n")
        self.assertEqual(self.resume_workflow(self.fixture.latest())[0].returncode, 0)
        self.assertEqual(self.workflow_calls()[1:], ["resume --cost-limit=none"])

    def test_unknown_price_stops_a_limited_check(self) -> None:
        environment = self.workflow()
        self.control("unpriced")
        _, reports = self.stop_at_limit()
        self.assertIn("incomplete (cost_limit: unknown_price)", self.summary_row(reports))
        summary = (reports / "summary.md").read_text()
        self.assertIn("--cost-limit=none</code>", summary)
        self.assertIn("Enter `none` in **Cost limit**", summary)
        resumed, _ = self.resume_workflow(self.fixture.latest(), "--cost-limit=none")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(environment["SPECULAR_WORKFLOW_RUN"], str(self.fixture.work / "workflow/run.py"))

    def test_resume_after_the_runner_stopped_without_a_result(self) -> None:
        self.stop_at_limit()
        run = self.fixture.latest()
        (run / "ci-result.json").unlink()
        resumed, reports = self.resume_workflow(run, "--cost-limit=5")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertTrue(json.loads((reports / run.name / "ci-result.json").read_text())["candidate"])

    def test_a_finished_workflow_is_published_without_running_it_again(self) -> None:
        self.stop_at_limit()
        run = self.fixture.latest()
        output = run / "workflow"
        finished = subprocess.run(
            [sys.executable, str(self.fixture.work / "workflow/run.py"), "resume", str(output), "--cost-limit=none"],
            env={**os.environ, "SPECULAR_CI_LOCK_FD": "0", "SPECULAR_RUN_LOCK_FD": "0"},
        )
        self.assertEqual(finished.returncode, 0)
        shutil.rmtree(run / "footest/.specular-output/spec")  # As if it stopped while it replaced the model.
        calls = self.workflow_calls()
        resumed, _ = self.resume_workflow(run)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(self.workflow_calls(), calls)

    def test_a_canceled_workflow_stops_and_resumes(self) -> None:
        environment = self.workflow()
        self.control("hang")
        self.fixture.change_source("one\n")
        event = {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")}
        pid = self.fixture.work / "workflow/pid"
        result, reports = self.event("push", event, "--workflow", extra_env=environment, signal_on=pid)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("incomplete (interrupted)", self.summary_row(reports))
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)
        self.control("hang", None)
        resumed, reports = self.resume_workflow(self.fixture.latest())
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertIn("| resumed | PASS |", self.summary_row(reports))

    def test_a_failed_workflow_can_resume(self) -> None:
        environment = self.workflow()
        self.control("fail")
        self.fixture.change_source("one\n")
        event = {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")}
        result, reports = self.event("push", event, "--workflow", extra_env=environment)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("| incomplete |", self.summary_row(reports))
        self.assertIn(
            "ERROR: update workflow did not complete (exit 1, status failed); see ", result.stdout + result.stderr
        )
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.control("fail", None)
        resumed, _ = self.resume_workflow(self.fixture.latest())
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)

    def test_files_of_earlier_checks_are_removed_when_no_check_needs_them(self) -> None:
        environment = self.workflow()
        self.prepare_pr()
        self.control("fail")
        self.open_pr("--workflow", extra_env=environment)
        stopped = self.fixture.latest()
        self.control("fail", None)
        states = stopped / "workflow/model/work/states/1.st"
        states.parent.mkdir(parents=True)
        states.write_bytes(b"\0" * 1_000_000)
        checked, _ = self.open_pr("--workflow", number=8, extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        run = self.fixture.latest()
        self.assertFalse((run / "case").exists())
        self.assertTrue(states.exists() and (stopped / "case").exists())
        self.squash()
        merged, reports = self.workflow_push(environment, "--merged-pr=8")
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertIn("| inherited PR result | PASS |", self.summary_row(reports))
        self.fixture.change_source("After the merge\n")
        pushed, reports = self.workflow_push(environment)
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertIn("| checked | PASS |", self.summary_row(reports))
        self.assertRegex(pushed.stdout, r"Removed \d+ MB of files that later checks do not need")
        self.assertFalse(states.exists() or (stopped / "ci-source").exists())
        self.assertTrue((stopped / "workflow/run.json").exists())
        self.assertTrue((run / "ci-source").exists())
        self.assertEqual(CIStore(self.ci).current()["source_commit"], self.fixture.git("rev-parse", "HEAD"))

    def fill_disk_during_a_check(self) -> Path:
        """The disk is full while the returned file exists, which the workflow writes in its first step."""
        running = self.fixture.work / "workflow/pid"
        with (self.root / "src/specular/runtime.py").open("a") as fixture:
            fixture.write(
                "\nimport shutil\nfrom types import SimpleNamespace\nactual = shutil.disk_usage\n"
                f"full = Path({str(running)!r}).exists\n"
                "shutil.disk_usage = lambda path: SimpleNamespace(free=0) if full() else actual(path)\n"
            )
        return running

    def test_a_check_stops_before_the_disk_is_full_and_resumes(self) -> None:
        environment = self.workflow()
        running = self.fill_disk_during_a_check()
        self.prepare_pr()
        self.control("hang")
        stopped, reports = self.open_pr("--workflow", extra_env=environment)
        self.assertEqual(stopped.returncode, 83, stopped.stdout + stopped.stderr)
        self.assertNotIn("Traceback", stopped.stdout + stopped.stderr)
        self.assertIn("| incomplete (disk_full) |", self.summary_row(reports))
        self.assertIn("less than 2 GB free", self.summary(reports))
        run = self.fixture.latest()
        waiting, reports = self.open_pr("--workflow", number=8, extra_env=environment)
        self.assertEqual(waiting.returncode, 83, waiting.stdout + waiting.stderr)
        self.assertIn("| incomplete (disk_full: not started) |", self.summary_row(reports))
        self.assertEqual(self.fixture.latest(), run)
        running.unlink()
        self.control("hang", None)
        checked, reports = self.open_pr("--workflow", number=8, extra_env=environment)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        resumed, reports = self.resume_workflow(run)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertIn("| resumed | PASS |", self.summary_row(reports))

    def test_a_result_of_two_workflow_versions_is_not_reused(self) -> None:
        environment, _ = self.stop_at_limit()
        script = Path(environment["SPECULAR_WORKFLOW_RUN"])
        original = script.read_text()
        run = self.fixture.latest()
        script.write_text(original + "# A newer version\n")
        self.assertEqual(self.resume_workflow(run)[0].returncode, 3)
        script.write_text(original)
        resumed, _ = self.resume_workflow(run, "--cost-limit=none")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertIn("Checker version or update workflow changed", resumed.stdout)
        snapshot = json.loads((run / "ci-result.json").read_text())["snapshot"]
        self.assertIsNone(CIStore(self.ci).snapshot(snapshot)["check_key"])

    def test_cost_limit_is_refused_where_it_would_not_work(self) -> None:
        self.write_config("trigger:\n  mode: auto\ncost_limit_usd:\n  per_run: 5\n")
        self.fixture.change_source("one\n")
        result, reports = self.push()
        self.assertEqual(result.returncode, 1)
        self.assertIn("cost_limit_usd only works with --workflow", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 0)
        self.assertEqual(list((self.ci / ".github-ci/attempts").glob("*")), [])
        for options, message in (
            (("--cost-limit=5",), "--cost-limit requires --resume-run-id"),
            (("--resume-run-id=run", "--cost-limit=$5"), "--cost-limit must be a number"),
        ):
            result, _ = self.event("workflow_dispatch", {}, *options, model=None)
            self.assertEqual(result.returncode, 1)
            self.assertIn(message, result.stderr)
        result = self.fixture.run_ci("--incremental", "--cost-limit=5")
        self.assertIn("--cost-limit requires --workflow", result.stderr)

        self.write_config("trigger:\n  mode: auto\n")
        run = self.fail_github_check()
        self.write_config("cost_limit_usd:\n  per_week: 5\n")
        result, _ = self.dispatch_resume(run.name)
        self.assertIn("cost_limit_usd only works for runs with --workflow", result.stderr)
        self.write_config("trigger:\n  mode: auto\n")
        result, _ = self.dispatch_resume(run.name, "--cost-limit=5")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--cost-limit only works for runs of the update workflow", result.stderr + result.stdout)
        self.assertEqual(self.calls(), 1)

    def test_template_passes_the_merged_pr_of_a_push(self) -> None:
        template = Path(__file__).resolve().parents[2] / "examples/ci/specular-ci.yml"
        jobs = yaml.safe_load(template.read_text())["jobs"]
        finder = jobs["merged-pr"]
        # Like authorize: a read-only token, and no checkout of the code.
        self.assertEqual(finder["if"], "github.event_name == 'push'")
        self.assertEqual(finder["permissions"], {"pull-requests": "read"})
        self.assertFalse(any("uses" in step for step in finder["steps"]))
        self.assertEqual(finder["steps"][0]["run"], "exec specular ci --find-merged-pr")
        job = jobs["check"]
        self.assertIn("merged-pr", job["needs"])
        self.assertEqual(job["env"]["MERGED_PR"], "${{ needs.merged-pr.outputs.merged_pr }}")
        script = next(step["run"] for step in job["steps"] if step.get("name") == "Check the update")
        command = self.fixture.work / "bin/specular"
        command.parent.mkdir()
        command.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        command.chmod(0o755)
        environment = {
            **{name: "" for name in job["env"]},
            "PATH": f"{command.parent}:{os.environ['PATH']}",
            "CI_DIR": "/ci",
            "GITHUB_WORKSPACE": "/source",
            "REPORTS": "/reports",
            "GITHUB_EVENT_NAME": "push",
            "SPECULAR_MODEL": "model",
        }
        common = ["ci", "--ci-dir=/ci", "--artifact=/source", "--reports-dir=/reports"]
        common += ["--agent=", "--model=model", "--effort=", "--workflow"]
        for number, options in (("", []), ("7", ["--merged-pr=7"])):
            result = subprocess.run(
                ["bash", "-c", script], env={**environment, "MERGED_PR": number}, capture_output=True, text=True
            )
            self.assertEqual((result.returncode, result.stdout.splitlines()), (0, [*common, *options]), result.stderr)

    def test_template_uses_the_update_workflow_unless_the_variable_turns_it_off(self) -> None:
        template = Path(__file__).resolve().parents[2] / "examples/ci/specular-ci.yml"
        job = yaml.safe_load(template.read_text())["jobs"]["check"]
        self.assertEqual(job["env"]["SPECULAR_CI_WORKFLOW"], "${{ vars.SPECULAR_CI_WORKFLOW }}")
        script = next(step["run"] for step in job["steps"] if step.get("name") == "Check the update")
        command = self.fixture.work / "bin/specular"
        command.parent.mkdir()
        command.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        command.chmod(0o755)
        environment = {
            **{name: "" for name in job["env"]},
            "PATH": f"{command.parent}:{os.environ['PATH']}",
            "CI_DIR": "/ci",
            "GITHUB_WORKSPACE": "/source",
            "REPORTS": "/reports",
            "GITHUB_EVENT_NAME": "push",
            "SPECULAR_MODEL": "model",
        }
        for value, used in (("", True), ("1", True), ("0", False)):
            with self.subTest(value=value):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={**environment, "SPECULAR_CI_WORKFLOW": value},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual("--workflow" in result.stdout.splitlines(), used)
        for value in ("true", "false", "on", "1 "):
            with self.subTest(value=value):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={**environment, "SPECULAR_CI_WORKFLOW": value},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertIn(f"SPECULAR_CI_WORKFLOW must be 0 or 1, not '{value}'", result.stderr)

    def test_template_passes_the_cost_limit_of_a_resumed_check(self) -> None:
        template = Path(__file__).resolve().parents[2] / "examples/ci/specular-ci.yml"
        workflow = yaml.safe_load(template.read_text())
        self.assertIn("cost_limit", workflow[True]["workflow_dispatch"]["inputs"])  # YAML reads the key "on" as true.
        job = workflow["jobs"]["check"]
        self.assertEqual(job["env"]["COST_LIMIT"], "${{ inputs.cost_limit }}")
        script = next(step["run"] for step in job["steps"] if step.get("name") == "Check the update")
        command = self.fixture.work / "bin/specular"
        command.parent.mkdir()
        command.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        command.chmod(0o755)
        environment = {
            **{name: "" for name in job["env"]},
            "PATH": f"{command.parent}:{os.environ['PATH']}",
            "CI_DIR": "/ci",
            "GITHUB_WORKSPACE": "/source",
            "REPORTS": "/reports",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "RESUME_RUN_ID": "my-run",
        }
        common = ["ci", "--ci-dir=/ci", "--artifact=/source", "--reports-dir=/reports", "--resume-run-id=my-run"]
        for limit, options in (("", []), ("none", ["--cost-limit=none"]), ("$5 x", ["--cost-limit=$5 x"])):
            result = subprocess.run(
                ["bash", "-c", script], env={**environment, "COST_LIMIT": limit}, capture_output=True, text=True
            )
            self.assertEqual((result.returncode, result.stdout.splitlines()), (0, [*common, *options]), result.stderr)
