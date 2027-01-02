"""Offline checks for the workflow runner."""

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import run
import stats
from test_bug_records import FIXED, bug


def suite_files(spec):
    return {p.name: p.read_text() for p in spec.iterdir()}


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        output = redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.case = self.root / "case"
        self.out = self.root / "run"
        for name in ("old-source", "new-source", "spec"):
            (self.case / name).mkdir(parents=True)
        (self.case / "spec/base.tla").write_text("old")
        (self.case / "model-scope.md").write_text("scope")
        (self.case / "answer.md").write_text("held out")
        skills = json.loads((run.HERE / "separate-properties.json").read_text())
        names = {r: [str((run.HERE / x).resolve()) for x in skills[r]] for r in ("model", "actions", "properties")}
        self.config = self.root / "without-tlc.json"
        self.config.write_text(json.dumps({**names, "checks": {}}))
        self.editors = self.root / "editors.json"
        self.editors.write_text(json.dumps({"model": names["model"], "properties": names["properties"], "checks": {}}))
        self.start = ["start", str(self.case), str(self.out), "--config", str(self.editors)]
        self.calls = []
        self.report = "ready"
        self.revision = None
        self.session = None
        self.tested = "updated"
        self.real_run = subprocess.run
        env = patch.dict(os.environ, TLA2TOOLS="", CODEX_HOME=str(self.root / "codex"), HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        cli = patch.object(run.subprocess, "run", side_effect=self.invoke)
        cli.start()
        self.addCleanup(cli.stop)

    def invoke(self, cmd, **kwargs):
        if cmd[0] != "codex":
            self.assertIn(cmd[0], (sys.executable, str(self.root / "missing")), "Only a test check may really run")
            return self.real_run(cmd, **kwargs)
        work = kwargs["cwd"]
        role = work.name
        self.calls.append((role, cmd))
        self.assertFalse((work / "answer.md").exists())
        self.assertEqual((work / "old-spec/base.tla").read_text(), "old")
        if role == "model":
            (work / "spec/base.tla").write_text("updated")
        elif role.startswith("actions-"):
            self.assertFalse((work / "model.md").exists())
            self.assertEqual((work / "spec/base.tla").read_text(), "updated")
            (work / "new-source/probe_test.go").write_text("probe")
            (work / "spec/base.tla").write_text("tested")
        else:
            self.assertFalse((work / "model.md").exists())
            if "resume" not in cmd:
                self.assertEqual((work / "spec/base.tla").read_text(), self.tested)
            (work / "spec/Update.tla").write_text("predicate")
            if self.revision:
                (work / "spec/base.tla").write_text(self.revision)
                (work / "spec/MC.tla").write_text("wrapper")
        events = [
            {"type": "thread.started", "thread_id": self.session or role + "-id"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": self.report}},
            {"type": "turn.completed"},
        ]
        for event in events:
            print(json.dumps(event), file=kwargs["stdout"])

    def test_action_testing_hands_on_the_repaired_model(self):
        self.tested = "tested"
        self.assertEqual(run.main([*self.start, "--config", str(self.config)]), 0)
        self.assertEqual([role for role, _ in self.calls], ["model", "actions-02", "properties"])
        self.assertIn("spec-code-faithfulness", (self.out / "actions.prompt.md").read_text())
        self.assertIn("+tested", (self.out / "02-actions.diff").read_text())
        self.assertEqual((self.out / "model/spec/base.tla").read_text(), "updated")
        self.assertEqual((self.out / "properties/spec/base.tla").read_text(), "tested")
        self.assertFalse((self.out / "properties/new-source/probe_test.go").exists())

    def test_action_handoff_preserves_deletions_and_renames(self):
        (self.case / "spec/Helper.tla").write_text("helper")
        (self.case / "spec/Old.cfg").write_text("config")
        self.tested = "tested"

        def repair(cmd, **kwargs):
            work = kwargs["cwd"]
            spec = work / "spec"
            if work.name == "properties":
                self.assertEqual(suite_files(spec), {"base.tla": "tested", "helper.tla": "helper"})
            self.invoke(cmd, **kwargs)
            if work.name.startswith("actions-"):
                (spec / "Old.cfg").unlink()
                (spec / "Helper.tla").rename(spec / "helper.tla")

        with patch.object(run.subprocess, "run", side_effect=repair):
            self.assertEqual(run.main([*self.start, "--config", str(self.config)]), 0)
        self.assertEqual(self.calls[-1][0], "properties")
        self.assertEqual(
            suite_files(self.out / "model/spec"), {"base.tla": "updated", "Helper.tla": "helper", "Old.cfg": "config"}
        )

    def test_action_handoff_rejects_symlinks_and_miscased_base(self):
        (self.case / "spec/Helper.tla").write_text("helper")
        (self.case / "spec/Old.cfg").write_text("config")
        expected = {"base.tla": "updated", "Helper.tla": "helper", "Old.cfg": "config"}
        config = json.loads(self.config.read_text())
        del config["properties"]
        self.config.write_text(json.dumps(config))

        def replace(cmd, **kwargs):
            self.invoke(cmd, **kwargs)
            work = kwargs["cwd"]
            if work.name.startswith("actions-"):
                path = work / "spec" / name
                if name == "base.TLA":
                    (work / "spec/base.tla").rename(path)
                else:
                    path.unlink()
                    path.symlink_to(f"../old-spec/{name}")

        with patch.object(run.subprocess, "run", side_effect=replace):
            for index, name in enumerate((*expected, "base.TLA")):
                with self.subTest(name=name):
                    out = self.root / f"run-{index}"
                    with self.assertRaises(SystemExit):
                        run.main(["start", str(self.case), str(out), "--config", str(self.config)])
                    self.assertEqual(json.loads((out / "run.json").read_text())["status"], "failed")
                    self.assertEqual(suite_files(out / "model/spec"), expected)
                    self.assertEqual(suite_files(out / "properties/spec"), expected)

    def test_handoff_and_repair(self):
        self.assertEqual(run.main(self.start), 0)
        self.assertEqual([role for role, _ in self.calls], ["model", "properties"])
        self.assertTrue(all("resume" not in cmd for _, cmd in self.calls))
        self.assertIn("tla-update-scope", (self.out / "model.prompt.md").read_text())
        self.assertIn("name: action-notes", (self.out / "model.prompt.md").read_text())
        self.assertIn("name: property-update", (self.out / "properties.prompt.md").read_text())
        self.assertIn("+updated", (self.out / "01-model.diff").read_text())
        self.assertEqual(run.main(["repair", str(self.out), "properties", "check timing"]), 0)
        self.assertEqual(run.main(["repair", str(self.out), "model", "refine state"]), 0)
        self.assertEqual([cmd[-2] for _, cmd in self.calls[2:]], ["properties-id", "model-id", "properties-id"])
        self.assertEqual((self.case / "spec/base.tla").read_text(), "old")
        self.assertTrue((self.out / "previous-spec-04/Update.tla").exists())

    def test_custom_skill_and_failure_evidence(self):
        (self.root / "custom.md").write_text("my scope rules")
        check = [sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(7)", "{spec}"]
        config = self.root / "experiment.json"
        config.write_text(json.dumps({"model": ["custom.md"], "properties": [], "checks": {"probe": check}}))
        self.assertEqual(run.main([*self.start, "--config", str(config)]), 2)
        self.assertIn("my scope rules", (self.out / "model.prompt.md").read_text())
        self.assertNotIn("name: property-update", (self.out / "properties.prompt.md").read_text())
        self.assertEqual((self.out / "checks-02/probe.log").read_text().strip(), str(self.out / "properties/spec"))
        self.assertEqual(json.loads((self.out / "run.json").read_text())["checks"], {"probe": "failed"})

    def test_property_step_may_change_any_module(self):
        self.revision = "refined"
        self.assertEqual(run.main(self.start), 0)
        self.assertEqual((self.out / "model/spec/base.tla").read_text(), "updated")
        self.assertEqual((self.out / "properties/spec/base.tla").read_text(), "refined")
        first = (self.out / "02-properties.diff").read_text()
        self.assertIn("-updated", first)
        self.assertIn("+refined", first)
        self.assertIn("b/spec/MC.tla", first)
        self.revision = "refined again"
        self.assertEqual(run.main(["repair", str(self.out), "properties", "check recovery"]), 0)
        self.assertEqual((self.out / "02-properties.diff").read_text(), first)
        self.assertIn("-refined", (self.out / "03-properties.diff").read_text())

    def test_builds_and_tlc_states_stay_in_their_step(self):
        def busy(cmd, **kwargs):
            self.invoke(cmd, **kwargs)
            work = kwargs["cwd"]
            (work / "new-source/target").mkdir()
            (work / "new-source/target/link").symlink_to("..")
            (work / "spec/states").mkdir()
            (work / "spec/base_TTrace_1.tla").write_text("trace")
            (work / "notes.txt").write_text("scratch")

        self.tested = "tested"
        with patch.object(run.subprocess, "run", side_effect=busy):
            self.assertEqual(run.main([*self.start, "--config", str(self.config)]), 0)
        self.assertNotIn("TTrace", (self.out / "02-actions.diff").read_text())
        self.assertNotIn("TTrace", (self.out / "03-properties.diff").read_text())

    def test_prompts_let_every_step_run_the_code_and_tlc(self):
        for role in ("model", "actions", "properties", "update", "bugs"):
            text = " ".join((run.HERE / f"{role}.md").read_text().split())
            self.assertIn("You may build and run the code", text)
            self.assertIn("SANY and TLC", text)

    def test_no_bans_that_only_an_experiment_needs(self):
        self.assertEqual(run.main(self.start), 0)
        self.assertTrue(all("--disable" not in cmd for _, cmd in self.calls))
        for role in (
            "model",
            "actions",
            "properties",
            "checking",
            "update",
            "review",
            "properties-and-checking",
            "bugs",
        ):
            self.assertNotRegex(
                (run.HERE / f"{role}.md").read_text(), "(?i)consult history|later\\s+versions|other agents|external"
            )

    def run_all(self, config, *extra):
        jar = self.root / "tla2tools.jar"
        jar.write_text("")
        with (
            patch.dict(os.environ, TLA2TOOLS=str(jar)),
            patch.object(run.checking, "install", return_value="stub"),
            patch.object(run.checking, "inventory"),
            patch.object(run.checking, "finalize", return_value={"review": []}),
            patch.object(run, "validate"),
        ):
            return run.main([*(extra or self.start[:3]), *(["--config", str(run.HERE / config)] if config else [])])

    def test_empty_skill_lists_do_not_request_origin_counts(self):
        config = self.root / "no-skills.json"
        config.write_text(json.dumps({"model": [], "checking": [], "bugs": [], "checks": {}}))
        with patch.dict(os.environ, TLA2TOOLS=str(self.case / "spec/base.tla")):
            run.prepare(self.case, self.out, config, None)
        for role in ("checking", "bugs"):
            prompt = (self.out / f"{role}.prompt.md").read_text()
            self.assertNotIn("four origins", prompt)
            self.assertNotIn("NEWLY_EXPOSED", prompt)

    def test_default_hunts_bugs_last_and_collects_all_reports(self):
        self.tested = "tested"
        self.report = "NO BUGS"
        self.assertEqual(self.run_all("default.json"), 0)
        self.assertEqual([role for role, _ in self.calls], ["model", "actions-02", "checking-03", "bugs-04"])
        known = (self.out / "bugs-04/known.md").read_text()
        self.assertEqual([x for x in known.splitlines() if x[:1] == "#"], ["# model", "# actions", "# checking"])
        bugs = (self.out / "bugs.prompt.md").read_text()
        self.assertIn("The list", bugs)
        self.assertEqual(bugs.count("name: bug-origin"), 1)
        self.assertIn("counts for all four origins", bugs)
        self.assertNotIn("preliminary", bugs.lower())
        for label in ("INTRODUCED", "NEWLY_EXPOSED", "PRE_EXISTING", "UNKNOWN"):
            self.assertIn(f"`{label}`", bugs)
        merged = (self.out / "checking.prompt.md").read_text()
        self.assertIn("Update the properties and check the model", merged)
        self.assertIn("name: property-update", merged)
        self.assertNotIn("NEWLY_EXPOSED", merged)
        self.report = (
            "BUGS\n\nINTRODUCED: 0 | NEWLY_EXPOSED: 0 | PRE_EXISTING: 1 | UNKNOWN: 0\n\n"
            "1. PRE_EXISTING: A retry applies an entry twice in both revisions."
        )
        self.assertEqual(self.run_all(None, "check", str(self.out)), 2)
        self.assertEqual([role for role, _ in self.calls][4:], ["checking-05", "bugs-06"])
        self.assertEqual((self.out / "bugs.md").read_text().strip(), self.report)
        self.assertNotIn("# bugs", (self.out / "bugs-06/known.md").read_text())

    def test_ci_bug_result_is_separate_from_the_workflow_status(self):
        self.tested = "tested"
        self.report = json.dumps(
            {
                "bugs": [
                    {
                        "key": "retry:duplicate",
                        "title": "Applied twice",
                        "origin": "INTRODUCED",
                        "detail": "retry.py:2, inferred from the diff.",
                    }
                ]
            }
        )
        args = [*self.start[:3], "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        self.assertEqual(self.run_all(None, *args), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(len(self.calls), 4)
        prompt = (self.out / "bugs.prompt.md").read_text()
        self.assertEqual(prompt.count("name: bug-origin"), 1)
        self.assertIn("Return only JSON", prompt)
        self.assertIn('{"bugs":[]}', prompt)
        self.assertNotIn("## The list", prompt)
        self.assertNotIn("Keep the first-line status", prompt)
        self.assertIn("INTRODUCED: 1", (self.out / "bugs.md").read_text())
        self.report = "NO BUGS"
        with self.assertRaises(SystemExit):
            self.run_all(None, "check", str(self.out))
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "INCOMPLETE")
        self.report = '{"bugs":[]}'
        self.assertEqual(self.run_all(None, "resume", str(self.out)), 2)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "WARNING")
        self.assertEqual([role for role, _ in self.calls[6:]], ["bugs-07"])

    def test_optional_attribution_uses_the_existing_bug_turn(self):
        self.editors.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        self.report = json.dumps(
            {
                "bugs": [
                    bug()
                    | {
                        "witness": {
                            "context": "cold start",
                            "trigger": "empty input",
                            "expected": "reject",
                            "actual": "crash",
                            "before": {"reached": True, "actual": "reject"},
                        }
                    }
                ]
            }
        )
        args = [*self.start, "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b", "--attribution"]
        self.assertEqual(run.main(args), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("witness", (self.out / "model.prompt.md").read_text())
        self.assertIn('"witness"', (self.out / "bugs.prompt.md").read_text())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(run.main(["attribute", str(self.out)]), 0)
        self.assertEqual(json.loads(output.getvalue())["comparisons"][0]["outcome"], "passed")
        self.assertEqual(len(self.calls), 2)

    def test_resume_ci_after_the_bug_step(self):
        self.editors.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        self.report = json.dumps({"bugs": [bug("PRE_EXISTING", "both")]})
        args = [*self.start, "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        with patch.object(run, "validate", side_effect=KeyboardInterrupt):
            self.assertEqual(run.main(args), 130)
        resume = ["resume", str(self.out)]
        # Stop again after the database commit but before either report is visible.
        with patch.object(run.bug_records, "_publish_files", side_effect=KeyboardInterrupt):
            self.assertEqual(run.main(resume), 130)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "INCOMPLETE")
        self.assertEqual(run.main(resume), 2)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "FAIL")
        self.assertIn("PRE_EXISTING: 1", (self.out / "bugs.md").read_text())
        self.assertEqual(len(json.loads((self.out / "run.json").read_text())["bugs"]), 1)
        self.assertEqual(len(self.calls), 2)
        with closing(run.bug_records._connect({"directory": self.root / "ci"})) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM checks").fetchone()[0], 1)

    def test_superseded_ci_run_cannot_resume(self):
        self.editors.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        ci = ["--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        with patch.object(run, "find_bugs", side_effect=KeyboardInterrupt):
            self.assertEqual(run.main([*self.start, *ci]), 130)
        self.report = '{"bugs":[]}'
        self.assertEqual(run.main([*self.start[:2], str(self.root / "newer"), *self.start[3:], *ci]), 0)
        self.calls.clear()
        with patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
            run.main(["resume", str(self.out)])
        self.assertIn("outdated CI run", err.getvalue())
        self.assertEqual(self.calls, [])

    def test_pr_merge_records_evidence_without_an_agent_run(self):
        self.editors.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        self.adapter_calls = []
        ci = ["--ci-dir", str(self.root / "ci")]
        self.report = json.dumps({"bugs": [bug("PRE_EXISTING", "both")]})
        checked = [*ci, "--base", "a", "--revision", "b", "--pr", "7"]
        with patch.object(run.subprocess, "run", side_effect=self.adapt):
            self.assertEqual(run.main([*self.start, *checked, "--pr-base", "a", "--agent", "claude-code"]), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["bugs"][0]["origin"], "PRE_EXISTING")
        self.assertEqual(len(self.adapter_calls), 2)
        with patch.object(run.subprocess, "run", side_effect=AssertionError("unexpected process")):
            self.assertEqual(run.main(["record-merge", *checked]), 0)
        after = self.root / "after"
        args = ["start", str(self.case), str(after), *self.start[3:], *ci, "--base", "b", "--revision", "c"]
        self.assertEqual(run.main(args), 2)
        known = json.loads((after / "ci-bugs.json").read_text())
        self.assertEqual(known["verdict"], "WARNING")
        self.assertEqual(known["bugs"][0]["id"], result["bugs"][0]["id"])
        self.assertEqual(known["bugs"][0]["origin"], "PRE_EXISTING")

    def test_record_merge_distinguishes_checked_pr_from_landed_source(self):
        directory = self.root / "ci"
        for base, revision, pr in (("a", "head", 7), ("a", "newer", None)):
            ci = run.bug_records.context(directory, base, revision, pr, base if pr else None)
            run.bug_records.begin(self.root, ci)
            run.bug_records.publish(self.root, ci, {"bugs": [bug()] if pr else []}, review=False)
        args = ["record-merge", "--ci-dir", str(directory), "--pr", "7", "--base", "newer", "--revision", "landed"]
        with patch.object(run.subprocess, "run", side_effect=AssertionError("unexpected process")):
            with self.assertRaises(SystemExit):
                run.main(args)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(run.main([*args, "--pr-revision", "head"]), 0)
        # The branch moved after the PR check, so the merged code needs a check.
        self.assertEqual(output.getvalue(), "check the merged code\n")
        branch = run.bug_records.context(directory, "newer", "landed", None, None)
        self.assertEqual(run.bug_records.prior(branch), {"handle:zero": "handle(1,0)"})

    def test_record_merge_of_the_latest_checked_pr_says_its_result_is_reusable(self):
        directory = self.root / "ci"
        ci = run.bug_records.context(directory, "a", "head", 7, "a")
        run.bug_records.begin(self.root, ci)
        run.bug_records.publish(self.root, ci, {"bugs": []}, review=False)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            args = ["record-merge", "--ci-dir", str(directory), "--pr", "7", "--base", "a", "--revision", "head"]
            self.assertEqual(run.main(args), 0)
        self.assertEqual(output.getvalue(), "reusable\n")

    def test_ignore_is_audited_and_does_not_launch_an_agent(self):
        self.tested = "tested"
        self.report = '{"bugs":[{"key":"x","title":"Retry","origin":"UNKNOWN","detail":"Possible race."}]}'
        args = [*self.start[:3], "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        self.assertEqual(self.run_all(None, *args), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        bug_id = result["bugs"][0]["id"]
        self.assertIn(bug_id, (self.out / "bugs.md").read_text())
        ignore = ["ignore", str(self.out), bug_id, "--actor", "maintainer", "--reason", "Retries are idempotent"]
        attempt = json.loads((self.out / "run.json").read_text())["ci"]["attempt"]
        with self.assertRaises(SystemExit):
            run.main([*ignore, "--attempt", "older-check"])
        with patch.object(run.subprocess, "run", side_effect=AssertionError("unexpected process")):
            self.assertEqual(run.main([*ignore, "--attempt", attempt]), 0)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "PASS")
        self.assertIn("Retries are idempotent", (self.out / "bugs.md").read_text())
        self.assertEqual(json.loads((self.out / "run.json").read_text())["status"], "completed")
        self.assertEqual(run.bug_records.prior(run.bug_records.context(self.root / "ci", "b", "c", None, None)), {})
        with self.assertRaises(SystemExit):
            run.main(ignore)
        self.assertEqual(self.run_all(None, "check", str(self.out)), 2)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "WARNING")

    def test_a_run_keeps_when_it_found_each_bug(self):
        self.editors.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        ci = ["--ci-dir", str(self.root / "ci")]
        pr = [*ci, "--pr", "7", "--pr-base", "a", "--base", "a"]
        race = {"key": "race", "title": "Race", "origin": "UNKNOWN", "detail": "Maybe a race."}
        zero, retry = bug(), bug(key="retry")

        def step(started, *args, bugs=None):
            self.report = json.dumps({"bugs": bugs})
            with patch.object(run.cost.time, "time", return_value=started):
                run.main([str(arg) for arg in args])

        def noted(out):
            return json.loads((out / "run.json").read_text())["bugs"]

        def found():
            return sorted(stats.find_bugs(stats.find([self.root])))

        start, push, after = self.start, self.root / "push", self.root / "after"
        with patch.object(run, "find_bugs", side_effect=KeyboardInterrupt):
            step(50, *start, *pr, "--revision", "b")
        self.assertEqual(noted(self.out), {})
        step(100, "resume", self.out, bugs=[zero, race])
        zero_id, race_id = (run.bug_records._bug_id(key) for key in ("handle:zero", "race"))
        first = {
            zero_id: {"reported": 100, "reproduced": 100, "reported_before": False},
            race_id: {"reported": 100, "reported_before": False},
        }
        self.assertEqual(noted(self.out), first)
        with patch.object(run, "find_bugs", side_effect=KeyboardInterrupt):
            step(150, "repair", self.out, "model", "Check again.")
        self.assertEqual(noted(self.out), first)
        step(200, "resume", self.out, bugs=[zero, dict(race, test=zero["test"])])
        first[race_id]["reproduced"] = 200
        self.assertEqual(noted(self.out), first)
        step(250, "ignore", self.out, zero_id, "--actor", "alice", "--reason", "By design")
        first[zero_id]["ignored"] = 250
        self.assertEqual(noted(self.out), first)
        self.assertEqual(found(), [(100, True, True), (200, True, False)])
        step(300, *start[:2], push, *start[3:], *pr, "--revision", "c", bugs=[zero, retry])
        step(350, "record-merge", *ci, "--pr", "7", "--base", "a", "--revision", "c")
        step(400, *start[:2], after, *start[3:], *ci, "--base", "c", "--revision", "d", bugs=[retry])
        self.assertTrue(all(entry["reported_before"] for entry in noted(after).values()))
        self.assertEqual(found(), [(100, True, True), (200, True, False), (300, True, False)])

    def test_ignore_after_resume_uses_the_recovered_check(self):
        self.editors.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        self.report = json.dumps({"bugs": [bug(), bug(name="handle(2,0)")]})
        args = [*self.start, "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        with patch.object(run, "validate", side_effect=KeyboardInterrupt):
            self.assertEqual(run.main(args), 130)
        resume = ["resume", str(self.out)]
        with patch.object(run.bug_records, "_publish_files", side_effect=KeyboardInterrupt):
            self.assertEqual(run.main(resume), 130)
        self.assertEqual(run.main(resume), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        bug_id = result["bugs"][0]["id"]
        self.assertIn("check", json.loads((self.out / "run.json").read_text())["ci"])
        self.assertEqual(run.main(["ignore", str(self.out), bug_id, "--actor", "alice", "--reason", "By design"]), 0)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "PASS")
        self.assertEqual(len(self.calls), 2)

    def test_ignore_recovers_interrupted_state_save_with_another_bug_still_open(self):
        self.editors.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        args = [*self.start, "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        bugs = [{"key": key, "title": key, "origin": "UNKNOWN", "detail": "Maybe a race."} for key in ("one", "two")]
        self.report = json.dumps({"bugs": bugs})
        self.assertEqual(run.main(args), 2)
        first, second = json.loads((self.out / "ci-bugs.json").read_text())["bugs"]
        ignore = ["ignore", str(self.out), first["id"], "--actor", "maintainer", "--reason", "Already checked"]
        with patch.object(run, "save", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            run.main(ignore)
        self.assertEqual(run.main(ignore), 2)
        self.assertEqual((self.out / "bugs.md").read_text().count("Already checked"), 1)
        state = json.loads((self.out / "run.json").read_text())
        self.assertEqual([name for name, entry in state["bugs"].items() if "ignored" in entry], [first["id"]])
        ignore[2] = second["id"]
        self.assertEqual(run.main(ignore), 0)
        self.assertEqual(len(self.calls), 2)

    def test_ignore_in_a_run_without_bug_records(self):
        self.editors.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        self.report = json.dumps({"bugs": [bug()]})
        self.assertEqual(
            run.main([*self.start, "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]), 2
        )
        state = json.loads((self.out / "run.json").read_text())
        (bug_id,) = state.pop("bugs")
        (self.out / "run.json").write_text(json.dumps(state))
        self.assertEqual(run.main(["ignore", str(self.out), bug_id, "--actor", "alice", "--reason", "By design"]), 0)

    def test_recheck_retains_review_status_and_invalidates_stale_results(self):
        self.tested = "tested"
        self.report = json.dumps(
            {"bugs": [{"key": "x", "title": "Retry", "origin": "UNKNOWN", "detail": "Maybe a race."}]}
        )
        args = [*self.start[:3], "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        self.assertEqual(self.run_all(None, *args), 2)
        self.report = '{"bugs":[]}'
        self.assertEqual(self.run_all(None, "check", str(self.out)), 2)
        self.assertIn("Retry", (self.out / "bugs.md").read_text())
        self.assertEqual(json.loads((self.out / "run.json").read_text())["reports"]["bugs"], "bugs.md")
        with patch.dict(os.environ, TLA2TOOLS=str(self.root / "missing.jar")), self.assertRaises(SystemExit):
            run.main(["check", str(self.out)])
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "INCOMPLETE")

    def assert_stale_run_rejected(self, out, reason):
        self.report = '{"bugs":[]}'
        self.calls.clear()
        files = [out / name for name in ("run.json", "ci-bugs.json", "bugs.md")]
        previous = [path.read_bytes() for path in files]
        for command in (["check", str(out)], ["repair", str(out), "model", "try again"]):
            with self.subTest(command=command):
                with patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
                    self.run_all(None, *command)
                self.assertIn(reason, err.getvalue())
                self.assertEqual(self.calls, [])
                self.assertEqual([path.read_bytes() for path in files], previous)

    def test_stale_branch_check_and_repair_preserve_newer_warnings(self):
        def start(out, base, revision, *extra):
            args = [*self.start[:2], str(out), "--ci-dir", str(self.root / "ci")]
            return self.run_all(None, *args, "--base", base, "--revision", revision, *extra)

        self.tested = "tested"
        self.report = '{"bugs":[]}'
        self.assertEqual(start(self.out, "a", "b"), 0)
        self.report = '{"bugs":[{"key":"x","title":"Retry","origin":"UNKNOWN","detail":"Possible race."}]}'
        self.assertEqual(start(self.root / "newer", "b", "c"), 2)
        self.assert_stale_run_rejected(self.out, "outdated branch run")

        pr = self.root / "pr"
        self.assertEqual(start(pr, "d", "head", "--pr", "1", "--pr-base", "d"), 2)
        result = json.loads((pr / "ci-bugs.json").read_text())
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(result["bugs"][0]["title"], "Retry")

    def test_rechecking_an_old_pr_fix_cannot_hide_a_recurrence(self):
        def start(head, bugs, fixed=None, pr="1"):
            self.report = json.dumps({"bugs": bugs, "fixed": fixed or {}})
            args = [*self.start[:2], str(self.root / head), "--ci-dir", str(self.root / "ci")]
            self.run_all(None, *args, "--base", "a", "--revision", head, "--pr", pr, "--pr-base", "a")
            return json.loads((self.root / head / "ci-bugs.json").read_text())["verdict"]

        self.tested = "tested"
        self.assertEqual(start("first", [bug()]), "FAIL")
        self.assertEqual(start("fixed", [], FIXED), "PASS")
        self.assertEqual(start("returned", [bug()]), "FAIL")
        self.assert_stale_run_rejected(self.root / "fixed", "outdated PR")
        self.assertEqual(start("quiet", []), "FAIL")

        # A different PR does not make this PR's latest run stale.
        self.assertEqual(start("other", [], pr="2"), "PASS")
        self.assertEqual(self.run_all(None, "check", str(self.root / "quiet")), 2)

    def test_latest_branch_recheck_can_restart_after_interrupted_save(self):
        self.tested = "tested"
        self.report = '{"bugs":[]}'
        args = [*self.start[:3], "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        self.assertEqual(self.run_all(None, *args), 0)
        with patch.object(run, "save", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_all(None, "check", str(self.out))
        self.assertEqual(self.run_all(None, "check", str(self.out)), 0)

    def test_failed_optional_check_does_not_hide_real_regression(self):
        cfg = {"model": [], "bugs": [], "checks": {"custom": [sys.executable, "-c", "raise SystemExit(1)"]}}
        self.editors.write_text(json.dumps(cfg))
        args = [*self.start, "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        self.report = '{"bugs":[]}'
        self.assertEqual(run.main(args), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        self.assertEqual(result["verdict"], "WARNING")
        self.assertIn("custom", result["warnings"][0])
        self.report = json.dumps(
            {
                "bugs": [
                    {
                        "key": "x",
                        "title": "Retry",
                        "origin": "INTRODUCED",
                        "detail": "Two writes",
                        "test": {"name": "retry()", "old": "pass", "new": "reproduced"},
                    }
                ]
            }
        )
        self.assertEqual(run.main(["repair", str(self.out), "model", "fix"]), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        self.assertEqual(result["verdict"], "FAIL")
        self.assertIn("custom", result["warnings"][0])

        def fail_sany(cmd, **kwargs):
            if cmd[0] == "java":
                self.assertIn("tla2sany.SANY", cmd)
                return subprocess.CompletedProcess(cmd, 1)
            return self.invoke(cmd, **kwargs)

        with (
            patch.dict(os.environ, TLA2TOOLS=str(self.case / "spec/base.tla")),
            patch.object(run.subprocess, "run", side_effect=fail_sany),
        ):
            self.assertEqual(run.main(["repair", str(self.out), "model", "fix"]), 2)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "INCOMPLETE")

    def test_unavailable_optional_tool_warns_in_ci(self):
        self.editors.write_text(
            json.dumps({"model": [], "bugs": [], "checks": {"custom": [str(self.root / "missing")]}})
        )
        self.report = '{"bugs":[]}'
        args = [*self.start, "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        self.assertEqual(run.main(args), 2)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "WARNING")
        self.assertIn("missing", (self.out / "checks-02/custom.log").read_text())

    def test_new_input_for_existing_bug_preserves_the_entire_report(self):
        self.tested = "tested"
        args = ["--ci-dir", str(self.root / "ci")]
        self.report = json.dumps({"bugs": [bug("PRE_EXISTING", "both")]})
        self.assertEqual(self.run_all(None, *self.start[:3], *args, "--base", "a", "--revision", "b"), 2)

        # The original input already crashed. The change also makes other inputs crash.
        easier = dict(bug("PRE_EXISTING", name="handle(2,0)"), match="easier")
        other = dict(bug("UNKNOWN", key="retry:twice", name="retry()"), title="Applied twice")
        self.report = json.dumps({"bugs": [easier, other]})
        self.out = self.root / "pr"
        pr = ["--base", "b", "--revision", "c", "--pr", "7", "--pr-base", "b"]
        self.assertEqual(self.run_all(None, "start", str(self.case), str(self.out), *args, *pr), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        self.assertEqual(result["verdict"], "FAIL")
        self.assertCountEqual([row["origin"] for row in result["bugs"]], ["PRE_EXISTING", "UNKNOWN"])
        for row in result["bugs"]:
            self.assertFalse(row["reported_before"])
            self.assertIn(row["title"], (self.out / "bugs.md").read_text())
        self.assertEqual(len(self.calls), 8)

    def test_missing_tlc_evidence_does_not_hide_reproduced_regression(self):
        self.tested = "tested"
        self.report = json.dumps(
            {
                "bugs": [
                    {
                        "key": "retry:twice",
                        "origin": "INTRODUCED",
                        "title": "Retry applied twice",
                        "detail": "retry.py:2",
                        "test": {"name": "retry()", "old": "pass", "new": "reproduced"},
                    }
                ]
            }
        )
        args = [*self.start[:3], "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        with (
            patch.dict(os.environ, TLA2TOOLS=str(self.case / "spec/base.tla")),
            patch.object(run.checking, "install", return_value="stub"),
            patch.object(run.checking, "inventory"),
            patch.object(run.checking, "finalize", return_value={"review": ["No TLC calls"], "incomplete": True}),
            patch.object(run, "validate"),
        ):
            self.assertEqual(run.main(args), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        self.assertEqual(result["verdict"], "FAIL")
        self.assertIn("TLC", " ".join(result["warnings"]))
        self.assertIn("Retry applied twice", (self.out / "bugs.md").read_text())
        self.report = '{"bugs":[]}'
        self.assertEqual(self.run_all(None, "check", str(self.out)), 2)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["bugs"][0]["title"], "Retry applied twice")

    def test_ci_requires_final_bug_report_and_separate_history(self):
        for config, directory in [("three-steps.json", self.root / "ci"), ("default.json", self.case / "ci")]:
            ci = run.bug_records.context(directory, "a", "b", None, None)
            with self.assertRaises(ValueError):
                run.prepare(self.case, self.out, run.HERE / config, None, ci=ci)
        self.assertEqual(self.calls, [])

    def test_ci_recheck_does_not_inherit_a_removed_validation(self):
        self.tested = "tested"
        self.report = '{"bugs":[]}'
        args = [*self.start[:3], "--ci-dir", str(self.root / "ci"), "--base", "a", "--revision", "b"]
        self.assertEqual(self.run_all(None, *args), 0)
        state = json.loads((self.out / "run.json").read_text())
        state.update(status="needs_review", checks={"sany-Update": "failed"})
        (self.out / "run.json").write_text(json.dumps(state))
        self.assertEqual(self.run_all(None, "check", str(self.out)), 0)
        self.assertEqual(json.loads((self.out / "ci-bugs.json").read_text())["verdict"], "PASS")

    def test_other_configs(self):
        self.tested = "tested"
        for name, steps in (
            ("three-steps.json", ["model", "actions-02", "checking-03"]),
            ("separate-properties.json", ["model", "actions-02", "properties", "checking-04"]),
        ):
            self.calls, self.out = [], self.root / name
            self.assertEqual(self.run_all(name, "start", str(self.case), str(self.out)), 0)
            self.assertEqual([role for role, _ in self.calls], steps)
            self.assertNotIn("NEWLY_EXPOSED", (self.out / "checking.prompt.md").read_text(), name)
        prompt = (self.root / "three-steps.json/model.prompt.md").read_text()
        self.assertIn("Update the model and its properties", prompt)
        self.assertIn("Question them with fresh eyes", (self.root / "three-steps.json/checking.prompt.md").read_text())

    def test_tlc_review_needs_the_jar(self):
        with patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
            run.main(self.start[:3])
        self.assertIn("TLA2TOOLS", err.getvalue())
        self.assertFalse(self.out.exists())

    def test_reject_scope_edit(self):
        def bad(cmd, **kwargs):
            self.invoke(cmd, **kwargs)
            if kwargs["cwd"].name == "properties":
                (kwargs["cwd"] / "model-scope.md").write_text("moved the goalposts")

        with (
            patch.object(run.subprocess, "run", side_effect=bad),
            self.assertRaisesRegex(SystemExit, "changed its inputs"),
        ):
            run.main(self.start)
        self.assertEqual(json.loads((self.out / "run.json").read_text())["status"], "failed")

    def test_reject_reused_session(self):
        self.session = "same"
        with self.assertRaisesRegex(SystemExit, "Unexpected session"):
            run.main(self.start)

    def adapt(self, cmd, **kwargs):
        """A stand-in for the Claude Code adapter that edits the workspace like the Codex stand-in."""
        if not cmd[0].endswith("/claude-code.sh"):
            return self.invoke(cmd, **kwargs)
        flags = dict(arg[2:].split("=", 1) for arg in cmd[1:])
        self.adapter_calls.append(flags)
        self.invoke(["codex"], cwd=kwargs["cwd"], stdout=io.StringIO())
        resume = Path(flags["resume-state"])
        if not resume.exists():
            resume.write_text(json.dumps({"session_id": kwargs["cwd"].name + "-id"}))
        Path(flags["log"].removesuffix(".log") + ".last-message.txt").write_text(self.report)

    def test_adapter_runs_every_turn_and_resumes_the_role_session(self):
        self.adapter_calls = []
        self.tested = "tested"
        start = [*self.start, "--config", str(self.config), "--agent", "claude-code", "--claude-alias", "wf"]
        with patch.object(run.subprocess, "run", side_effect=self.adapt):
            self.assertEqual(run.main(start), 0)
            self.assertEqual(run.main(["repair", str(self.out), "model", "refine state"]), 0)
            self.assertEqual(run.main(["repair", str(self.out), "properties", "check timing"]), 0)
        resumes = [Path(c["resume-state"]).name for c in self.adapter_calls]
        self.assertEqual(
            resumes,
            ["model.resume.json", "02-actions.resume.json", "properties.resume.json"]
            + ["model.resume.json", "05-actions.resume.json", "properties.resume.json"]
            + ["properties.resume.json"],
        )
        self.assertTrue(all(c["effort"] == "high" and c["claude-alias"] == "wf" for c in self.adapter_calls))
        self.assertIn("refine state", Path(self.adapter_calls[3]["prompt-file"]).read_text())
        state = json.loads((self.out / "run.json").read_text())
        self.assertEqual(state["sessions"]["model"], "model-id")
        self.assertEqual(state["agent"], "claude-code")

    def test_empty_claude_effort_survives_repair(self):
        self.adapter_calls = []
        with patch.object(run.subprocess, "run", side_effect=self.adapt):
            self.assertEqual(run.main([*self.start, "--agent", "claude-code", "--effort="]), 0)
            self.assertEqual(run.main(["repair", str(self.out), "model", "refine state"]), 0)
        self.assertEqual([call["effort"] for call in self.adapter_calls], [""] * 4)

    def test_adapter_turns_keep_the_llm_and_account_of_the_start(self):
        work = {"CLAUDE_MODEL": "sonnet", "CLAUDE_ALIAS": "work"}
        other = {"CLAUDE_MODEL": "haiku", "CLAUDE_ALIAS": "other"}
        flags = ["--model", "opus", "--claude-alias", "wf"]
        for variable in work:
            os.environ.pop(variable, None)
        for name, extra, first, later, expected in (
            ("unset", [], work, {}, ("sonnet", "work")),
            ("changed", [], work, other, ("sonnet", "work")),
            ("added", [], {}, other, ("", "claude")),
            ("flags", flags, work, other, ("opus", "wf")),
        ):
            with self.subTest(name=name), patch.object(run.subprocess, "run", side_effect=self.adapt):
                self.adapter_calls, out = [], str(self.root / name)
                with patch.dict(os.environ, first):
                    start = ["start", str(self.case), out, *self.start[3:], "--agent", "claude-code", *extra]
                    self.assertEqual(run.main(start), 0)
                with patch.dict(os.environ, later):
                    self.assertEqual(run.main(["repair", out, "model", "refine state"]), 0)
                    self.assertEqual(self.run_all(None, "check", out), 0)
                used = [(call.get("model"), call.get("claude-alias")) for call in self.adapter_calls]
                self.assertEqual(used, [expected] * 5)

    def test_adapter_failure_fails_the_run(self):
        def fail(cmd, **kwargs):
            if not cmd[0].endswith("/claude-code.sh"):
                return self.invoke(cmd, **kwargs)
            raise subprocess.CalledProcessError(75, cmd)

        with patch.object(run.subprocess, "run", side_effect=fail), self.assertRaises(SystemExit):
            run.main([*self.start, "--agent", "claude-code"])
        self.assertEqual(json.loads((self.out / "run.json").read_text())["status"], "failed")

    def test_adapter_without_answer_fails_the_run(self):
        def silent(cmd, **kwargs):
            self.adapter_calls = []
            self.adapt(cmd, **kwargs)
            if cmd[0].endswith("/claude-code.sh"):
                Path(cmd[2].removeprefix("--log=").removesuffix(".log") + ".last-message.txt").unlink()

        with patch.object(run.subprocess, "run", side_effect=silent), self.assertRaisesRegex(SystemExit, "Incomplete"):
            run.main([*self.start, "--agent", "claude-code"])
        self.assertEqual(json.loads((self.out / "run.json").read_text())["status"], "failed")

    def test_codex_runs_without_agent(self):
        with patch.dict(os.environ, CLAUDE_MODEL="sonnet", CLAUDE_ALIAS="work"):
            self.assertEqual(run.main(self.start), 0)
        self.assertTrue(all(cmd[0] == "codex" and "--model" not in cmd for _, cmd in self.calls))
        self.assertFalse(any("model_reasoning_effort" in arg for _, cmd in self.calls for arg in cmd))
        self.assertNotIn("agent", json.loads((self.out / "run.json").read_text()))

    def test_codex_effort_survives_repair(self):
        self.assertEqual(run.main([*self.start, "--effort", "high"]), 0)
        self.assertEqual(run.main(["repair", str(self.out), "model", "refine state"]), 0)
        self.assertTrue(any("resume" in cmd for _, cmd in self.calls))
        for _, cmd in self.calls:
            option = cmd.index('model_reasoning_effort="high"')
            self.assertEqual(cmd[option - 1], "-c")
            if "resume" in cmd:
                self.assertLess(option, cmd.index("resume"))

    def test_codex_default_effort_leaves_the_choice_to_codex(self):
        self.assertEqual(run.main([*self.start, "--effort", "default"]), 0)
        self.assertFalse(any("model_reasoning_effort" in arg for _, cmd in self.calls for arg in cmd))


if __name__ == "__main__":
    unittest.main()
