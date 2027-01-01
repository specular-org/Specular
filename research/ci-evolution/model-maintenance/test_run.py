"""Offline checks of the runner with a stand-in for the agent and for SANY."""

import io
import json
import os
import stat
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import run

AGENT = """#!{python}
import json, os, sys
from pathlib import Path
text, work = sys.stdin.read(), Path.cwd()
name = work.parent.name
with open(os.environ["CALLS"], "a") as log:
    log.write(json.dumps([name, sys.argv[1:], text]) + "\\n")
print(json.dumps({{"type": "system", "session_id": "s-" + name}}), flush=True)
if name == os.environ.get("BREAK") and "Continue" not in text:
    sys.exit(1)
yes = os.environ.get("ANSWER", "yes")
says = {{
    "screen": {{"behavior": yes, "promise": "no", "risk": "no", "component": "no"}},
    "list-model": {{"steps": [{{"kind": "adjust", "what": "s"}}, {{"kind": "check", "what": "t"}}]}},
    "list-guarantees": {{"promises": [{{"what": "p"}}], "components": []}},
    "list-risks": {{"outside": [], "risks": [{{"what": "r"}}, {{"what": "q"}}]}},
}}
def write_evidence():
    row = {{"id": "prm-1", "promise": "p", "source": "s", "out_of_scope": "why"}}
    (work / "evidence/promises.json").write_text(json.dumps({{"promises": [row]}}))
    (work / "evidence/index.json").write_text(os.environ.get("EVIDENCE", '{{"evidence": []}}'))
note = {{"id": "N1", "operators": ["Go"], "what": "w", "because": "b", "held_by": "nothing", "differs": True}}
answer = "NO BUGS"
if "Return only JSON" in text:
    answer = os.environ["BUGS"]
elif "Not finished" in text and "JSON" in text:
    answer = os.environ["BUGS_AGAIN"]
if name in says:
    answer = "Here it is " + json.dumps(says[name])
elif name.startswith("read-"):
    answer = json.dumps({{"notes": [note]}})
elif name == "update":
    if (work / "list.json").exists():
        entries = json.loads((work / "list.json").read_text())["entries"]
        if "Not finished" not in text:
            entries = entries[1:]
        out = [{{"id": e["id"], "status": "open" if e["id"] == "R2" else "settled"}} for e in entries]
        for entry in out:
            if entry["id"].startswith("P") and not os.environ.get("FORGET"):
                entry["kept_as"] = ["prm-1"]
        (work / "work/entries.json").write_text(json.dumps({{"entries": out}}))
        write_evidence()
    (work / "spec/base.tla").write_text("updated")
elif name.startswith("settle-"):
    claims = json.loads((work / "claims.json").read_text())["claims"]
    out = [{{"id": c["id"], "verdict": "false", "matters": True}} for c in claims]
    out.append({{"id": "X1", "verdict": "true", "matters": False}})
    (work / "work/claims.json").write_text(json.dumps({{"claims": out}}))
elif name == "repair":
    claims = json.loads((work / "verdicts.json").read_text())["claims"]
    out = [{{"id": c["id"], "status": "repaired"}} for c in claims if c["matters"]]
    (work / "work/verdicts.json").write_text(json.dumps({{"claims": out}}))
    (work / "spec/base.tla").write_text("repaired")
elif name == "keep":
    write_evidence()
print(json.dumps({{"type": "result", "result": answer}}))
"""
MODEL = """---- MODULE base ----
EXTENDS Naturals
VARIABLE x
Go(n) == x' = n
Stop == x' = 0
Crash(n) ==
    x' = 3 * n
Next ==
    \\/ \\E n \\in 1..2 : Go(n)
    \\/ Stop
    \\/ \\E n \\in 1..2 :
        \\/ Crash(n)
Spec == Next
====
"""


NESTED = """---- MODULE base ----
VARIABLES net, disk
Send(n) ==
    \\/ net' = net \\cup {n} /\\ UNCHANGED disk
    \\/ net' = {} /\\ UNCHANGED disk
Lose == net' = {} /\\ UNCHANGED disk
Disk(name) == CASE name = "save" -> disk' = net [] name = "load" -> disk' = {}
Step(name) == Disk(name) /\\ UNCHANGED net
Ready(n) == n \\in net
Network ==
    \\/ \\E n \\in {1, 2} : Ready(n) /\\ Send(n)
    \\* \\/ Old
    \\/ Lose
Next == Network \\/ Step("save") \\/ Step("load")
Spec == net = {} /\\ disk = {} /\\ [][Next]_<<net, disk>>
====
"""


class FlowTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.case, self.out, self.calls = root / "case", root / "run", root / "calls"
        for name in ("old-source", "new-source", "spec", "bin"):
            (self.case / name if name != "bin" else root / name).mkdir(parents=True)
        (self.case / "spec/base.tla").write_text(MODEL)
        (self.case / "model-scope.md").write_text("scope")
        (self.case / "update.patch").write_text("patch")
        (root / "tla2tools.jar").write_text("")
        self.calls.write_text("")
        for name, text in (("claude", AGENT.format(python=sys.executable)), ("java", "#!/bin/sh\nexit 0\n")):
            (root / "bin" / name).write_text(text)
            (root / "bin" / name).chmod(stat.S_IRWXU)
        path = f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}"
        env = {"PATH": path, "CALLS": str(self.calls), "TLA2TOOLS": str(root / "tla2tools.jar")}
        env["TLC_COMMUNITY_MODULES"] = ""
        self.env = patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)

    def go(self, action, *more):
        with redirect_stdout(io.StringIO()):
            run.main([action, str(self.case), str(self.out), *more])

    def seen(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def test_update_lists_and_settles_every_entry(self):
        self.go("update")
        ids = [entry["id"] for entry in json.loads((self.out / "list.json").read_text())["entries"]]
        self.assertEqual(ids, ["S1", "S2", "P1", "R1", "R2"])
        self.assertEqual((self.out / "spec/base.tla").read_text(), "updated")
        self.assertEqual((self.out / "report.md").read_text(), "NO BUGS\n")
        self.assertEqual([e["id"] for e in json.loads((self.out / "open.json").read_text())["entries"]], ["R2"])
        names = [call[0] for call in self.seen()]
        self.assertEqual(names.count("update"), 2)  # the first answer left out an entry
        self.assertIn("missing ids: ['S1']", self.seen()[-1][2])
        self.assertIn("MODULE base", (self.out / "update/work/old-spec/base.tla").read_text())

    def test_readers_cannot_edit(self):
        self.go("update")
        for name, command, _ in self.seen():
            tools = command[command.index("--tools") + 1].split(",")
            self.assertEqual("Edit" in tools, name == "update")

    def test_simple_change_gets_one_session(self):
        with patch.dict(os.environ, ANSWER="no"):
            self.go("update")
        self.assertEqual([call[0] for call in self.seen()], ["screen", "update"])
        self.assertFalse((self.out / "list.json").exists())

    def test_interrupted_run_goes_on_in_its_session(self):
        with patch.dict(os.environ, BREAK="list-risks"), self.assertRaises(SystemExit):
            self.go("update")
        before = len(self.seen())
        self.go("update")
        later = self.seen()[before:]
        self.assertEqual([call[0] for call in later], ["list-risks", "update", "update"])
        self.assertEqual(later[0][1][-2:], ["--resume", "s-list-risks"])

    def test_audit_shares_the_actions(self):
        self.assertEqual(run.actions(self.case / "spec"), ["Go", "Stop", "Crash"])
        self.go("audit", "--parts", "2")
        texts = {name: text for name, _, text in self.seen()}
        self.assertIn("Go, Stop", texts["read-1"])
        self.assertIn("Crash", texts["read-2"])
        claims = json.loads((self.out / "verdicts.json").read_text())["claims"]
        self.assertEqual([claim["id"] for claim in claims], ["1.N1", "1.X1", "2.N1", "2.X1"])
        self.assertEqual((self.out / "spec/base.tla").read_text(), "repaired")
        self.assertTrue((self.out / "repair/work/evidence/2/claims.json").exists())

    def test_actions_of_a_nested_model(self):
        (self.case / "spec/base.tla").write_text(NESTED)
        self.assertEqual(run.actions(self.case / "spec"), ["Send", "Lose", "save", "load"])
        self.assertEqual(run.shares(self.case / "spec"), ["Send, Lose, save, load"])
        (self.case / "spec/base.tla").write_text("---- MODULE base ----\nVARIABLE x\nSpec == x = 0\n====\n")
        self.assertEqual(
            run.shares(self.case / "spec", 2)[1], "part 2 of 2 of the actions that Next reaches, in its order"
        )

    def test_audit_parts_run_apart_from_the_change(self):
        self.go("audit")
        self.assertFalse((self.out / "read-1/work/old-source").exists())
        self.assertFalse((self.out / "read-1/work/update.patch").exists())

    def test_wrong_input_is_refused(self):
        (self.case / "update.patch").unlink()
        with self.assertRaises(SystemExit), patch.object(sys, "stderr", io.StringIO()) as err:
            self.go("update")
        self.assertIn("update.patch", err.getvalue())

    def checked(self, base, revision, bugs, *more, action="update", again=""):
        """One run with the bug record. Returns the bugs of ci-bugs.json by title, and the verdict."""
        self.out = self.out.with_name(f"run-{revision}")
        found = [
            {"key": key, "title": key, "origin": "INTRODUCED", "detail": "d", **test} for key, test in bugs.items()
        ]
        answer = json.dumps({"bugs": found, "notes": "changed"})
        versions = [
            "--ci-dir",
            str(self.out.with_name("ci")),
            "--revision",
            revision,
            *(["--base", base] if base else []),
        ]
        with patch.dict(os.environ, BUGS=again or answer, BUGS_AGAIN=answer):
            self.go(action, *versions, *more)
        result = json.loads((self.out / "ci-bugs.json").read_text())
        return {bug["title"]: bug for bug in result["bugs"]}, result["verdict"]

    def test_update_knows_what_was_reported_before(self):
        finding = {"id": "MC-1", "title": "Old bug", "affected_code": ["src/a.c:3"], "summary": "s"}
        (self.case / "spec/findings.json").write_text(json.dumps({"findings": [finding]}))
        ran = {"test": {"name": "t(1)", "old": "pass", "new": "reproduced"}}
        bugs, verdict = self.checked("r0", "r1", {"m:new": ran})
        self.assertEqual((self.out / "update/work/known.md").read_text(), "- `a:old-bug`: Old bug\n")
        self.assertEqual(
            {title: bug["reported_before"] for title, bug in bugs.items()}, {"m:new": False, "Old bug": True}
        )
        self.assertEqual(verdict, "FAIL")
        text = (self.out / "bugs.md").read_text()
        self.assertIn("1. **m:new**", text)
        self.assertIn("1 older bug is still on record", text)
        self.assertNotIn("Old bug", text)
        self.assertIn("changed", text)  # the notes of the session
        self.assertFalse((self.out / "report.md").exists())
        # The next change does not mention either of them. Both stay on record, and neither is new.
        bugs, verdict = self.checked("r1", "r2", {})
        self.assertIn("- `m:new`: m:new Inputs: t(1)\n", (self.out / "update/work/known.md").read_text())
        self.assertEqual(
            {title: bug["reported_before"] for title, bug in bugs.items()}, {"m:new": True, "Old bug": True}
        )
        self.assertEqual(verdict, "WARNING")
        text = (self.out / "bugs.md").read_text()
        self.assertIn("2 older bugs are still on record", text)
        self.assertNotIn("**", text)
        # A later change shows one of them with another input. Then it is listed again, as an old one.
        self.checked("r2", "r3", {"m:new": {"test": {"name": "t(2)", "old": "reproduced", "new": "reproduced"}}})
        text = (self.out / "bugs.md").read_text()
        self.assertRegex(text, r"1\. \*\*m:new\*\* .*, reported before\)")
        self.assertIn("1 older bug is still on record", text)

    def test_answer_without_the_bugs_is_asked_for_again(self):
        bugs, _ = self.checked("r0", "r1", {"m:new": {}}, again="I found one bug.")
        self.assertEqual(list(bugs), ["m:new"])
        self.assertIn("is not the JSON object", self.seen()[-1][2])

    def test_bugs_of_an_audit_are_on_record_for_the_first_update(self):
        ran = {"test": {"name": "t(1)", "old": "unknown", "new": "reproduced"}}
        _, verdict = self.checked(None, "r0", {"m:audit": ran}, action="audit")
        self.assertEqual(verdict, "FAIL")
        bugs, verdict = self.checked("r0", "r1", {})
        self.assertTrue(bugs["m:audit"]["reported_before"])
        self.assertEqual(verdict, "WARNING")

    def test_finished_check_is_not_run_again(self):
        self.checked("r0", "r1", {"m:new": {}})
        before = len(self.seen())
        (self.out / "bugs.md").unlink()
        self.checked("r0", "r1", {})
        self.assertEqual(len(self.seen()), before)
        self.assertIn("m:new", (self.out / "bugs.md").read_text())

    def test_developer_can_ignore_a_bug_of_this_flow(self):
        (self.case / "spec/base.tla").write_text(MODEL)
        with patch.dict(os.environ, ANSWER="no"):
            bugs, _ = self.checked("r0", "r1", {"m:new": {}})
        command = [sys.executable, str(run.WORKFLOW / "run.py"), "ignore", str(self.out), bugs["m:new"]["id"]]
        done = subprocess.run([*command, "--actor", "a", "--reason", "b"], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("PASS", done.stdout)

    def test_target_branch_with_unchecked_changes_needs_its_source(self):
        record = ("--ci-dir", str(self.out.parent / "ci"), "--revision", "r2", "--base", "r0", "--pr", "7")
        with redirect_stderr(io.StringIO()) as said, self.assertRaises(SystemExit):
            self.go("update", *record, "--pr-base", "r1")
        self.assertIn("main-source", said.getvalue())

    @unittest.skipUnless(os.getenv("REAL_TLA2TOOLS"), "needs a real tla2tools.jar")
    def test_module_that_does_not_parse_is_reported(self):
        self.env.stop()
        self.addCleanup(self.env.start)
        spec = self.case / "spec"
        agent = run.Agent("claude", None, [Path(os.environ["REAL_TLA2TOOLS"])])
        run.parsed(agent, spec)
        (spec / "base.tla").write_text(MODEL.replace("x' = 0", "x' = Missing"))
        with self.assertRaisesRegex(ValueError, "base.tla does not parse"):
            run.parsed(agent, spec)

    def test_update_session_knows_the_target_branch(self):
        (self.case / "main-source").mkdir()
        self.go("update")
        there = {path.parents[1].name for path in self.out.glob("*/work/main-source")}
        self.assertEqual(there, {"update"})

    def test_rationale_is_part_of_the_tasks_that_change_the_model(self):
        self.go("update")
        first = next(text for name, _, text in self.seen() if name == "update")
        self.assertIn("Do not pile up.", first)
        self.assertIn("Do not pile up.", run.prompt("audit-repair"))
        for path in (run.HERE / "prompts").glob("*.md"):
            self.assertNotIn("{RATIONALE}", run.prompt(path.stem))

    def test_promises_go_from_one_change_to_the_next(self):
        self.go("update")
        (self.out / "evidence").rename(self.case / "evidence")
        self.out = self.out.with_name("second")
        self.go("update")
        for name in ("list-model", "list-guarantees", "list-risks", "update"):
            text = (self.out / name / "work/promises.md").read_text()
            self.assertIn("- `prm-1`: p (from: s) **out of scope: why**", text)
        self.assertFalse((self.out / "screen/work/promises.md").exists())

    def test_audit_leaves_the_promises_for_the_first_update(self):
        self.go("audit")
        self.assertEqual([call[0] for call in self.seen()], ["read-1", "settle-1", "repair", "keep"])
        self.assertTrue((self.out / "evidence/promises.json").exists())

    def test_promise_of_the_list_has_to_stay(self):
        with patch.dict(os.environ, FORGET="yes"), self.assertRaises(SystemExit) as stop:
            self.go("update")
        self.assertIn("P1: `kept_as` names no promise", str(stop.exception))

    def test_property_that_tlc_does_not_confirm_goes_back(self):
        claim = {"id": "p", "claim": "c", "relied_on_by": "users", "kind": "property", "expect": "violated"}
        entry = {**claim, "module": "base", "config": "none.cfg", "property": "P"}
        with patch.dict(os.environ, EVIDENCE=json.dumps({"evidence": [entry]})), self.assertRaises(SystemExit) as stop:
            self.go("update")
        self.assertIn("p: TLC no longer reports P", self.seen()[-1][2])
        self.assertIn("No usable result", str(stop.exception))

    def test_effort_reaches_every_session(self):
        self.go("update", "--effort", "medium")
        for _, command, _ in self.seen():
            self.assertEqual(command[command.index("--effort") + 1], "medium")


if __name__ == "__main__":
    unittest.main()
