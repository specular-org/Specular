"""Offline checks of the runner with a stand-in for the agent and for SANY."""

import io
import json
import os
import signal
import stat
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import run

# Stands in for the Claude Code adapter and for the Codex CLI. Every turn costs $0.50 with Claude Code and $0.23 with
# Codex. HANG, BREAK and LOSE name the session that waits, fails or is not saved.
AGENT = """#!{python}
import json, os, signal, sys, time
from datetime import datetime, timezone
from pathlib import Path
codex, work = Path(sys.argv[0]).name == "codex", Path.cwd()
name, own = work.parent.name, f"s-{{work.parent.parent.name}}-{{work.parent.name}}"
home = Path(os.environ["CODEX_HOME"] if codex else os.environ["HOME"])
if codex:
    text, resumed = sys.stdin.read(), "resume" in sys.argv
    sid = sys.argv[-2] if resumed else own
    saved = home / f"sessions/rollout-{{sid}}.jsonl"
else:
    flags = dict(arg[2:].split("=", 1) for arg in sys.argv[1:])
    log, state = Path(flags["log"]), Path(flags["resume-state"])
    text, resumed = Path(flags["prompt-file"]).read_text(), state.exists()
    sid = own
    saved = home / f".{{flags['claude-alias']}}/projects/p/{{sid}}.jsonl"
with open(os.environ["CALLS"], "a") as calls:
    calls.write(json.dumps([name, sys.argv[1:], text, resumed]) + "\\n")
saved.parent.mkdir(parents=True, exist_ok=True)
if codex:
    print(json.dumps({{"type": "thread.started", "thread_id": sid}}), flush=True)
    count = saved.read_text().count("token_count") + 1 if resumed else 1
    used = {{"input_tokens": 200000 * count, "cached_input_tokens": 100000 * count, "output_tokens": 1000 * count}}
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    rows = [] if resumed else [("session_meta", {{"id": sid, "session_id": sid}})]
    rows += [("turn_context", {{"model": os.environ.get("PRICED", "known")}})]
    rows += [("event_msg", {{"type": "token_count", "info": {{"total_token_usage": used}}}})]
    with saved.open("a") as stream:
        for kind, payload in rows:
            stream.write(json.dumps({{"timestamp": stamp, "type": kind, "payload": payload}}) + "\\n")
else:
    state.write_text(json.dumps({{"session_id": sid}}))
    if name != os.environ.get("LOSE"):
        saved.touch()
if name == os.environ.get("HANG"):
    if os.environ.get("STUBBORN"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (Path(os.environ["CALLS"]).parent / "pid").write_text(str(os.getpid()))
    time.sleep(60)
if name in (os.environ.get("BREAK"), os.environ.get("LOSE")) and "Continue" not in text:
    if codex:
        print(json.dumps({{"type": "turn.failed", "error": {{"message": "Blocked."}}}}))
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
    (work / "work/states").mkdir(exist_ok=True)
    (work / "work/states/1.st").write_bytes(bytes(200000))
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
if codex:
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": answer}}}}))
    print(json.dumps({{"type": "turn.completed", "usage": {{"reasoning_output_tokens": 0, **used}}}}))
else:
    used = dict(inputTokens=10, outputTokens=5, cacheReadInputTokens=100, cacheCreationInputTokens=20, costUSD=0.5)
    log.with_suffix(".usage.json").write_text(json.dumps({{"total_cost_usd": 0.5, "model_usage": {{"m": used}}}}))
    log.with_suffix(".raw.json").write_text(json.dumps({{"subtype": "success"}}))
    log.with_suffix(".last-message.txt").write_text(answer)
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


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name).resolve()
        self.case, self.out, self.calls = root / "case", root / "run", root / "calls"
        for name in ("old-source", "new-source", "spec", "bin"):
            (self.case / name if name != "bin" else root / name).mkdir(parents=True)
        (self.case / "spec/base.tla").write_text(MODEL)
        (self.case / "model-scope.md").write_text("scope")
        (self.case / "update.patch").write_text("patch")
        (root / "tla2tools.jar").write_text("")
        self.calls.write_text("")
        agent = AGENT.format(python=sys.executable)
        for name, text in (("adapter", agent), ("codex", agent), ("java", "#!/bin/sh\nexit 0\n")):
            (root / "bin" / name).write_text(text)
            (root / "bin" / name).chmod(stat.S_IRWXU)
        path = f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}"
        env = {"PATH": path, "CALLS": str(self.calls), "TLA2TOOLS": str(root / "tla2tools.jar")}
        env |= {"HOME": str(root), "CODEX_HOME": str(root / "codex")}
        env |= dict.fromkeys(("TLC_COMMUNITY_MODULES", "CLAUDE_MODEL", "CLAUDE_ALIAS"), "")
        prices = {"input": 2.0, "cached": 0.2, "output": 10.0, "limit": 272_000}
        table = {"as_of": "2026-12-01", "models": {"known": prices}}
        self.env = patch.dict(os.environ, env)
        for patcher in (
            self.env,
            patch.object(run, "ADAPTER", root / "bin/adapter"),
            patch.object(run, "POLL_SECONDS", 0.1),
            patch("specular.adapters.utils.pricing.load_prices", return_value=table),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, *argv):
        """Run a command. Returns its exit code and output."""
        with redirect_stdout(io.StringIO()) as output:
            code = run.main([str(arg) for arg in argv])
        return code, output.getvalue()

    def go(self, action, *more):
        return self.main(action, self.case, self.out, *more)

    def refuse(self, message, *argv):
        with redirect_stderr(io.StringIO()) as said, self.assertRaises(SystemExit) as stop:
            self.main(*argv)
        self.assertEqual(stop.exception.code, 2)
        self.assertIn(message, said.getvalue())

    def state(self):
        return json.loads((self.out / "run.json").read_text())

    def seen(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]


class FlowTest(Fixture):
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
        for name, command, *_ in self.seen():
            (tools,) = [flag for flag in command if flag.startswith("--tools=")]
            self.assertEqual("Edit" in tools, name == "update")

    def test_simple_change_gets_one_session(self):
        with patch.dict(os.environ, ANSWER="no"):
            self.go("update")
        self.assertEqual([call[0] for call in self.seen()], ["screen", "update"])
        self.assertFalse((self.out / "list.json").exists())

    def test_audit_shares_the_actions(self):
        self.assertEqual(run.actions(self.case / "spec"), ["Go", "Stop", "Crash"])
        self.go("audit", "--parts", "2")
        texts = {name: text for name, _, text, _ in self.seen()}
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
        self.refuse("update.patch", "update", self.case, self.out)
        self.assertFalse(self.out.exists())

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

    def test_developer_can_ignore_a_bug_of_a_finished_run(self):
        finding = {"id": "MC-1", "title": "Old bug"}
        (self.case / "spec/findings.json").write_text(json.dumps({"findings": [finding]}))
        with patch.dict(os.environ, ANSWER="no"):
            bugs, verdict = self.checked(
                "r0", "r1", {"m:new": {"test": {"name": "t", "old": "pass", "new": "reproduced"}}}
            )
        self.assertEqual((verdict, self.state()["status"]), ("FAIL", "needs_review"))
        command = ["ignore", self.out, bugs["m:new"]["id"], "--actor", "a", "--reason", "b"]
        self.refuse("has changed", *command, "--attempt", "earlier")
        code, output = self.main(*command, "--attempt", self.state()["ci"]["attempt"])
        self.assertEqual((code, output), (2, f"WARNING {self.out / 'ci-bugs.json'}\n"))
        text = (self.out / "bugs.md").read_text()
        self.assertNotIn("**m:new**", text)
        self.assertIn("1 older bug is still on record", text)
        code, output = self.main("ignore", self.out, bugs["Old bug"]["id"], "--actor", "a", "--reason", "b")
        self.assertEqual((code, output), (0, f"PASS {self.out / 'ci-bugs.json'}\n"))
        state = self.state()
        self.assertEqual(state["status"], "completed")
        self.assertIn("ignored", state["bugs"][bugs["m:new"]["id"]])

    def test_merge_of_a_checked_pr_is_recorded(self):
        pr = ("--ci-dir", self.root / "ci", "--pr", 7)
        self.assertEqual(self.main("last-complete-check", *pr), (0, "null\n"))
        self.checked("r0", "r1", {}, "--pr", "7", "--pr-base", "r0")
        check = json.loads(self.main("last-complete-check", *pr)[1])
        self.assertEqual(check, {"path": str(self.out), "revision": "r1"})
        self.assertEqual(self.main("record-merge", *pr, "--base", "r0", "--revision", "r1"), (0, "reusable\n"))
        self.refuse("", "record-merge", *pr, "--base", "r0", "--revision", "other")

    def test_target_branch_with_unchecked_changes_needs_its_source(self):
        record = ("--ci-dir", str(self.out.parent / "ci"), "--revision", "r2", "--base", "r0", "--pr", "7")
        self.refuse("main-source", "update", self.case, self.out, *record, "--pr-base", "r1")

    @unittest.skipUnless(os.getenv("REAL_TLA2TOOLS"), "needs a real tla2tools.jar")
    def test_module_that_does_not_parse_is_reported(self):
        self.env.stop()
        self.addCleanup(self.env.start)
        spec = self.case / "spec"
        agent = run.Agent(self.out, {}, [Path(os.environ["REAL_TLA2TOOLS"])])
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
        first = next(text for name, _, text, _ in self.seen() if name == "update")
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

    def test_settings_reach_every_session(self):
        self.go("update", "--effort", "high", "--model", "m")
        for _, command, *_ in self.seen():
            self.assertLessEqual({"--effort=high", "--model=m", "--claude-alias=claude"}, set(command))

    def test_large_files_of_a_check_are_removed(self):
        (self.case / "new-source/code.py").write_text("code")
        self.checked("r0", "r1", {})
        self.assertTrue((self.out / "update/work/new-source/code.py").exists())
        self.assertFalse((self.out / "update/work/work/states").exists())
        self.assertEqual((self.out / "spec/base.tla").read_text(), "updated")


class SessionTest(Fixture):
    """What a run costs, where it stops, and how it goes on."""

    agent, name, usd = "claude-code", "update", 0.5

    def begin(self, *more):
        return self.go("update", "--agent", self.agent, *(["--model", "known"] if self.agent == "codex" else []), *more)

    def resume(self, *more):
        return self.main("resume", self.out, *more)

    def names(self):
        return [name for name, *_ in self.seen()]

    def test_every_turn_is_counted_once(self):
        code, output = self.begin()
        state = self.state()
        self.assertEqual((code, state["status"]), (0, "completed"))
        self.assertEqual(sorted(name[3:] for name in state["turns"]), sorted(self.names()))
        self.assertEqual([int(name[:2]) for name in state["turns"]], list(range(1, 7)))
        self.assertEqual((round(state["cost"]["usd"], 6), state["cost"]["complete"]), (round(6 * self.usd, 6), True))
        self.assertIn(f"Cost: ${6 * self.usd:.2f}\n", output)
        self.assertTrue(all(turn["seconds"] is not None for turn in state["usage"].values()))

    def test_failed_session_goes_on_where_it_stopped(self):
        for again in (self.begin, self.resume):
            with self.subTest(again=again.__name__):
                self.out = self.root / again.__name__
                self.calls.write_text("")
                with patch.dict(os.environ, BREAK="list-risks"), self.assertRaises(SystemExit) as stop:
                    self.begin()
                self.assertIn("list-risks failed", str(stop.exception))
                self.assertIn(f"resume {self.out}", str(stop.exception))
                self.assertEqual(self.state()["status"], "failed")
                before = len(self.seen())
                self.assertEqual(again()[0], 0)
                later = self.seen()[before:]
                self.assertEqual([call[0] for call in later], ["list-risks", "update", "update"])
                self.assertEqual((later[0][2], later[0][3]), ("Continue the task from where you stopped.\n", True))
                self.assertEqual(
                    round(self.state()["cost"]["usd"], 6), round((6 + (self.agent == "codex")) * self.usd, 6)
                )

    def test_settings_stay_for_the_whole_run(self):
        with patch.dict(os.environ, BREAK="screen"), self.assertRaises(SystemExit):
            self.begin("--effort", "high")
        for flag, value in (("--effort", "low"), ("--model", "other"), ("--agent", "other")):
            value = value if flag != "--agent" else next(name for name in run.AGENTS if name != self.agent)
            self.refuse("started with another", "update", self.case, self.out, flag, value)
        self.refuse("belongs to another run", "audit", self.case, self.out)
        self.assertEqual(self.resume()[0], 0)
        self.assertTrue(all(any("high" in flag for flag in command) for _, command, *_ in self.seen()))

    def test_stop_before_the_next_turn_at_the_cost_limit(self):
        code, output = self.begin("--cost-limit", self.usd)
        self.assertEqual((code, self.state()["status"], self.names()), (3, "incomplete", ["screen"]))
        self.assertIn(f"reached its cost limit of ${self.usd:.2f}. Raise it with --cost-limit", output)
        self.assertIn(f"resume {self.out} --cost-limit USD", output)
        self.assertEqual(self.resume()[0], 3)
        self.assertEqual(self.names(), ["screen"])
        self.assertEqual(self.resume("--cost-limit", "none")[0], 0)
        self.assertEqual(self.names().count("screen"), 1)

    def test_rejected_result_is_not_corrected_beyond_the_limit(self):
        self.assertEqual(self.begin("--cost-limit", 5 * self.usd)[0], 3)
        self.assertEqual(self.names().count("update"), 1)
        self.assertEqual(self.resume("--cost-limit", 100)[0], 0)

    def test_unknown_cost_stops_a_run_with_a_limit(self):
        with patch.object(run.cost, f"{self.agent.split('-')[0]}_usage", side_effect=KeyError("tokens")):
            code, output = self.begin("--cost-limit", 50)
        self.assertEqual((code, self.names()), (3, ["screen"]))
        self.assertIn(f"resume {self.out} --cost-limit none", output)
        self.assertEqual(self.resume("--cost-limit", 50)[0], 3)
        self.assertEqual(self.resume("--cost-limit", "none")[0], 0)
        self.assertEqual(self.state()["cost"]["complete"], False)

    def test_invalid_limits(self):
        for limit in ("0", "-1", "0.001", "nan", "inf", "", "$5", "None"):
            with self.subTest(limit=limit):
                self.refuse("--cost-limit", "update", self.case, self.out, f"--cost-limit={limit}")
        self.assertFalse(self.out.exists())

    def test_session_that_was_not_saved_starts_over(self):
        with patch.dict(os.environ, BREAK="update"), self.assertRaises(SystemExit):
            self.begin()
        (self.out / "update/work/spec/base.tla").write_text("half done")
        for saved in self.root.glob("**/*s-run-update.jsonl"):
            saved.unlink()
        self.assertEqual(self.resume()[0], 0)
        first = [call for call in self.seen() if call[0] == "update"][1]
        self.assertIn("list.json holds", first[2])
        self.assertFalse(first[3])

    def apart(self, hang):
        """Start the run in a process group of its own, and wait until the session HANG works."""
        code = (
            "import sys; sys.path.insert(0, sys.argv.pop(1)); import run; from pathlib import Path; "
            "run.ADAPTER = Path(sys.argv.pop(1)); raise SystemExit(run.main())"
        )
        command = [sys.executable, "-c", code, str(run.HERE), str(run.ADAPTER)]
        command += ["update", str(self.case), str(self.out), "--agent", self.agent]
        with patch.dict(os.environ, HANG=hang):
            process = subprocess.Popen(command, start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        pid = self.root / "pid"
        deadline = time.monotonic() + 60
        while not (pid.exists() and pid.read_text()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        return process, int(pid.read_text())

    def gone(self, pid):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"Process {pid} still runs")

    def test_agent_that_outlives_the_runner(self):
        process, agent = self.apart("update")
        process.kill()
        process.wait()
        with self.assertRaisesRegex(SystemExit, "still working"):
            self.resume()
        os.kill(agent, signal.SIGKILL)
        self.gone(agent)
        self.assertEqual(self.resume()[0], 0)
        self.assertEqual(self.seen()[-2][2], "Continue the task from where you stopped.\n")
        killed = self.state()["usage"]["05-update"]
        self.assertEqual((killed["seconds"], killed["complete"]), (None, False))

    def test_interrupted_run_leaves_no_agent_behind(self):
        for hang in ("list-model", "update"):
            with self.subTest(hang=hang):
                self.out = self.root / hang
                process, agent = self.apart(hang)
                os.kill(process.pid, signal.SIGINT)
                output = process.communicate(timeout=30)[0]
                self.assertEqual((process.returncode, self.state()["status"]), (130, "interrupted"))
                self.assertIn(f"resume {self.out}", output)
                self.gone(agent)
                self.assertEqual(self.resume()[0], 0)
                (self.root / "pid").unlink()

    def test_only_one_runner_at_a_time(self):
        self.begin()
        with run.locked(self.out / "run.lock"):
            self.refuse("still working", "resume", self.out)
        self.refuse("No started run", "resume", self.root / "other")


class CodexSessionTest(SessionTest):
    agent, usd = "codex", 0.23

    def test_sandbox_depends_on_the_session(self):
        self.begin()
        for name, command, *_ in self.seen():
            mode = command[command.index("--sandbox") + 1]
            self.assertEqual(mode, "workspace-write" if name == "update" else "read-only")
            self.assertIn('model_reasoning_effort="medium"', command)

    def test_stop_in_a_turn_at_the_cost_limit(self):
        with patch.dict(os.environ, HANG="list-model"):
            code, _ = self.begin("--cost-limit", 2.5 * self.usd)
        self.assertEqual(code, 3)
        state = self.state()
        self.assertEqual((state["status"], state["cost"]["complete"]), ("incomplete", False))
        self.gone(int((self.root / "pid").read_text()))
        self.assertEqual(self.resume("--cost-limit", 50)[0], 0)

    def test_price_that_is_not_listed_stops_the_turn(self):
        with patch.dict(os.environ, HANG="screen", PRICED="new"):
            code, output = self.begin("--cost-limit", 5)
        self.assertEqual(code, 3)
        self.assertIn("price of a turn is unknown. Remove it with --cost-limit none", output)
        self.gone(int((self.root / "pid").read_text()))

    def test_agent_that_does_not_stop_is_killed(self):
        wait = subprocess.Popen.wait
        quick = patch.object(subprocess.Popen, "wait", lambda self, timeout=None: wait(self, timeout and 0.1))
        with quick, patch.dict(os.environ, HANG="screen", STUBBORN="yes"):
            self.assertEqual(self.begin("--cost-limit", 0.1)[0], 3)
        self.gone(int((self.root / "pid").read_text()))

    def test_cost_that_cannot_be_read_yet_is_read_again(self):
        actual, failures = run.cost.codex_usage, [OSError()]

        def read(*args):
            if failures:
                raise failures.pop()
            return actual(*args)

        with patch.object(run.cost, "codex_usage", read), patch.dict(os.environ, HANG="screen"):
            code, output = self.begin("--cost-limit", 0.1)
        self.assertEqual((code, failures), (3, []))
        self.assertIn("reached its cost limit", output)

    def test_reason_of_a_failed_turn(self):
        with patch.dict(os.environ, BREAK="screen"), self.assertRaisesRegex(SystemExit, "01-screen failed: Blocked."):
            self.begin()


class AdapterTest(Fixture):
    """One short update through the real adapter, with a stand-in for the Claude Code CLI."""

    def test_short_update(self):
        cli = """#!{python}
import json, os, sys
from pathlib import Path
name, text = Path.cwd().parent.name, sys.stdin.read()
open(os.environ["CALLS"], "a").write(json.dumps([name, sys.argv[1:], text, "--resume" in sys.argv]) + "\\n")
saved = Path(os.environ["CLAUDE_CONFIG_DIR"], f"projects/p/s-{{name}}.jsonl")
saved.parent.mkdir(parents=True, exist_ok=True)
saved.touch()
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "s-" + name}}), flush=True)
says = {{"behavior": "no", "promise": "no", "risk": "no", "component": "no"}}
answer = json.dumps(says) if name == "screen" else "NO BUGS"
used = dict(inputTokens=1, outputTokens=1, cacheReadInputTokens=0, cacheCreationInputTokens=0, costUSD=0.25)
done = {{"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": answer}}
print(json.dumps({{**done, "session_id": "s-" + name, "total_cost_usd": 0.25, "modelUsage": {{"m": used}}}}))
"""
        (self.root / "bin/claude").write_text(cli.format(python=sys.executable))
        (self.root / "bin/claude").chmod(stat.S_IRWXU)
        real = run.HERE.parents[2] / "scripts/launch/adapters/claude-code.sh"
        with patch.object(run, "ADAPTER", real):
            code, _ = self.go("update")
        self.assertEqual((code, self.state()["cost"]), (0, {"usd": 0.5, "complete": True}))
        self.assertEqual((self.out / "report.md").read_text(), "NO BUGS\n")
        for name, command, *_ in self.seen():
            tools = command[command.index("--tools") + 1]
            self.assertEqual(tools, "Read,Grep,Glob,Bash" + (",Edit,Write" if name == "update" else ""))
            self.assertIn("--strict-mcp-config", command)
        self.assertTrue((self.out / "update/02-update.jsonl").read_text())


if __name__ == "__main__":
    unittest.main()
