"""The attribution experiment cannot decide a verdict, including on an unsuccessful replay."""

import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import bug_records
import run
from test_bug_records import bug


def evidence(**changes):
    return (
        dict(
            trigger="evict",
            context="queue capacity 3, tasks 1..5",
            expected="ack <= 3",
            actual="ack > 3",
            before="unknown",
            file="queue.py",
            symbol="finish",
        )
        | changes
    )


def observed(outcome, **changes):
    return (
        dict(
            target="target",
            key="handle:zero",
            input="handle(1,0)",
            build="bin",
            outcome=outcome,
            reached={"unknown": None, "absent": None, "unavailable": None, "missed": False}.get(outcome, True),
            context="queue capacity 3, tasks 1..5",
            trigger="evict",
            expected="ack <= 3",
            actual="ack <= 3" if outcome == "passed" else "ack > 3",
        )
        | changes
    )


class AttributionTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "check"
        self.folder.mkdir()
        self.ci = bug_records.context(self.root / "history", "old", "head", 7, "target")
        self.bug = bug() | {"witness": evidence()}
        self.exe = str(self.root / "tool")

    def publish(self, bugs):
        bug_records.begin(self.folder, self.ci)
        raw = bug_records.parse(json.dumps({"bugs": bugs}), attribution=True)
        bug_records.publish(self.folder, self.ci, raw, review=False)
        self.write_state()

    def write_state(self):
        self.state = self.folder / "run.json"
        self.state.write_text(json.dumps({"ci": self.ci, "status": "needs_review"}))

    def read(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(run.main(["attribute", str(self.folder), *args]), 0)
        return json.loads(out.getvalue())["comparisons"]

    def test_does_not_change_publication_or_reuse_a_skipped_base(self):
        self.bug["witness"]["before"] = {"reached": True, "actual": "ack <= 3"}
        self.publish([self.bug])
        paths = [self.folder / f for f in ("ci-bugs.json", "bugs.md", "run.json")] + [
            self.root / "history/bugs.sqlite3"
        ]
        before = [p.read_bytes() for p in paths]
        self.assertNotIn(b"witness", before[0])
        self.assertEqual(json.loads(before[0])["verdict"], "FAIL")
        (item,) = self.read()
        self.assertEqual(item["outcome"], "unknown")
        self.assertIn("target", item["reason"])
        self.assertTrue(item["baseline"]["before"]["reached"])
        self.assertEqual(before, [p.read_bytes() for p in paths])

    def test_classify_old_observations_only_when_consistent(self):
        cases = [
            ("pass", "passed", "passed"),
            ("pass", "missed", "missed"),
            ("unknown", "different", "different"),
            ("absent", "absent", "absent"),
            ("reproduced", "same", "same"),
            ("unknown", "unavailable", "unavailable"),
            ("pass", "same", "unknown"),
            ("reproduced", "passed", "unknown"),
            ("unknown", "passed", "unknown"),
        ]
        self.ci["base"] = "target"
        inputs = []
        for i, (old, tag, _) in enumerate(cases):
            observation = {"passed": "ack <= 3", "same": "ack > 3", "different": "panic", "missed": "ok"}
            before = {"reached": tag != "missed", "actual": observation[tag]} if tag in observation else tag
            row = bug(name=str(i)) | {"witness": evidence(before=before)}
            row["test"]["old"] = old
            inputs.append(row)
        self.publish(inputs)
        self.assertEqual([x["outcome"] for x in self.read()], [x[2] for x in cases])

    def test_nearby_only_on_missed_and_same_build(self):
        self.publish([self.bug])
        for extra, expected in [
            (observed("same", input="other"), "nearby"),
            (observed("same", input="other", build="new"), "missed"),
            (observed("same", input="other", reached=False), "missed"),
            (observed("same"), "missed"),
            (observed("passed", input="other"), "missed"),
            ({k: v for k, v in observed("unavailable", input="other").items() if k != "build"}, "missed"),
        ]:
            with patch("attribution.invoke", side_effect=[observed("missed", actual="no eviction"), extra]) as runner:
                (row,) = self.read("--replay", self.exe)
                self.assertEqual(row["outcome"], expected)
                self.assertEqual([p.args[1]["nearby"] for p in runner.call_args_list], [False, True])
                self.assertEqual(len({p.args[2] for p in runner.call_args_list}), 1)

    def test_no_actual_output_needed_if_no_code_ran(self):
        self.publish([self.bug])
        for tag in ("unavailable", "absent"):
            with patch("attribution.invoke", return_value=observed(tag, actual="", build="")):
                (row,) = self.read("--replay", self.exe)
                self.assertEqual(row["outcome"], tag)

    def test_reject_wrong_observations(self):
        self.publish([self.bug])
        for reply in [
            observed("same", target="old"),
            observed("absent", actual="ack > 3"),
            observed("unknown", reached=True),
            observed("same", input="different"),
            observed("same", context="other"),
            observed("same", actual="timeout"),
            observed("passed", actual="panic"),
            observed("passed", reached=False),
            observed("same", reached=None),
            observed("missed", reached=True),
            {k: v for k, v in observed("passed").items() if k != "reached"},
            observed("same", expected=""),
            observed("same", trigger="other"),
            observed("same", build=""),
            observed("same", key="wrong"),
            observed("same", revision="old"),
            observed("same", pr=100),
            observed("same", nearby=True),
            {},
            ValueError("timeout"),
        ]:
            with patch("attribution.invoke", side_effect=[reply]):
                (row,) = self.read("--replay", self.exe)
                self.assertEqual(row["outcome"], "unknown")
                self.assertIn("replay_error", row)

    def test_invite_review_only_when_needed_and_keep_it_advisory(self):
        self.publish([self.bug])
        for response in ("same", "passed", "different"):
            with patch(
                "attribution.invoke",
                side_effect=[
                    observed(
                        response, actual={"same": "ack > 3", "passed": "ack <= 3", "different": "panic"}[response]
                    ),
                    {"note": "Check the older implementation."},
                ],
            ) as call:
                (row,) = self.read("--replay", self.exe, "--investigate", self.exe)
                self.assertEqual(row["outcome"], response)
                self.assertEqual(call.call_count, 2 if response == "different" else 1)
                self.assertEqual("note" in row, response == "different")

    def test_unusable_metadata_or_inference_never_runs_a_test(self):
        self.publish([self.bug | {"witness": ["bad"]}, bug(proof="unverified", key="other")])
        with patch("attribution.invoke") as call:
            (row,) = self.read("--replay", self.exe)
            self.assertEqual(row["outcome"], "unknown")
            call.assert_not_called()

    def test_private_history_drops_extraneous_witness_data(self):
        sample = self.bug | {"witness": evidence(log="raw logs", before={"reached": False, "extra": "raw logs"})}
        inferred = bug(proof="unverified", key="other") | {"witness": evidence()}
        report = bug_records.parse(json.dumps({"bugs": [sample, inferred]}), attribution=True)
        self.assertNotIn("raw logs", json.dumps(report))
        self.assertEqual(report["bugs"][0]["witness"]["before"], {"reached": False})
        self.assertNotIn("witness", report["bugs"][1])
        self.publish([sample])
        with closing(sqlite3.connect(self.root / "history/bugs.sqlite3")) as db:
            self.assertNotIn("raw logs", db.execute("SELECT report FROM checks").fetchone()[0])
        sample["witness"] = evidence(before={"context": "other", "reached": True, "actual": "ack <= 3"})
        self.assertNotIn(
            "before", bug_records.parse(json.dumps({"bugs": [sample]}), attribution=True)["bugs"][0]["witness"]
        )
        sample["witness"] = evidence(trigger="x" * 2048)
        self.publish([sample])
        self.assertEqual(self.read()[0]["outcome"], "unknown")

    def test_review_does_not_use_up_the_budget_before_other_replays(self):
        self.publish([self.bug, bug(name="second") | {"witness": evidence()}])
        replies = [observed("unknown"), observed("same", input="second"), {"note": "Check logs."}]
        with patch("attribution.invoke", side_effect=replies) as call:
            first, second = self.read("--replay", self.exe, "--investigate", self.exe)
            self.assertEqual([c.args[1]["kind"] for c in call.call_args_list], ["replay", "replay", "investigate"])
            self.assertEqual(first["note"], "Check logs.")
            self.assertEqual(second["outcome"], "same")

    def test_ignored_findings_do_not_reappear(self):
        self.ci["base"] = "target"
        self.publish([self.bug])
        fid = bug_records._bug_id(self.bug["key"])
        bug_records.ignore(self.folder, self.ci, fid, "dev", "not a bug")
        self.write_state()
        self.assertEqual(self.read(), [])

    def test_overlong_input_is_never_sent_to_a_helper(self):
        self.publish([bug(name="x" * 1025) | {"witness": evidence()}])
        with patch("attribution.invoke") as call:
            (row,) = self.read("--replay", self.exe, "--investigate", self.exe)
            call.assert_not_called()
            self.assertEqual(row["outcome"], "unknown")

    def test_reviewer_receives_short_prose(self):
        self.publish([self.bug | {"detail": "d" * 8000}])
        with patch("attribution.invoke", return_value={"note": "Inspect code"}) as call:
            self.read("--investigate", self.exe)
            self.assertLessEqual(len(call.call_args.args[1]["detail"]), 1024)

    def test_stale_snapshot_rejected(self):
        self.publish([self.bug])
        self.ci["revision"] = "other"
        self.write_state()
        with self.assertRaises(SystemExit):
            self.read()

    def test_search_range_tracks_the_observation(self):
        self.publish([self.bug])
        for tag, start, end in [("passed", "target", "head"), ("same", "old", "target"), ("unknown", "old", "head")]:
            with (
                patch("attribution.invoke", return_value=observed(tag)),
                patch("attribution.rank", return_value=[]) as rank,
            ):
                (row,) = self.read("--repo", str(self.root / "source"), "--replay", self.exe)
                self.assertEqual(rank.call_args.args[1:3], (start, end))
                self.assertEqual(row["search"], {"after": start, "through": end})

    def test_investigator_is_capped_and_untrusted_locations_are_omitted(self):
        self.publish([self.bug | {"witness": evidence(file="../outside")}, bug(name="second")])
        with patch("attribution.invoke", return_value={"note": "Review this"}) as call:
            first, second = self.read("--investigate", self.exe)
            self.assertEqual(call.call_count, 1)
            self.assertNotIn("file", call.call_args.args[1]["witness"])
            self.assertIn("note", first)
            self.assertNotIn("note", second)

    def test_nearby_does_not_exclude_changes_in_this_pr(self):
        self.publish([self.bug])
        responses = [observed("missed"), observed("same", input="another")]
        with patch("attribution.invoke", side_effect=responses), patch("attribution.rank", return_value=[]):
            (row,) = self.read("--repo", str(self.root / "source"), "--replay", self.exe)
        self.assertEqual(row["outcome"], "nearby")
        self.assertEqual(row["search"], {"after": "old", "through": "head"})

    def test_legacy_check_and_incompatible_database(self):
        self.publish([self.bug])
        check = self.ci.pop("check")
        self.write_state()
        with self.assertRaises(SystemExit):
            self.read()
        self.ci["check"] = check
        self.write_state()
        with closing(sqlite3.connect(self.root / "history/bugs.sqlite3")) as db, db:
            db.execute("UPDATE snapshots SET records='3' WHERE scope='history-format'")
        with self.assertRaises(SystemExit):
            self.read()

    def test_retry_does_not_reject_valid_witness_fields(self):
        text = "Result: " + json.dumps({"bugs": [self.bug]})
        with self.assertRaises(json.JSONDecodeError) as error:
            bug_records.parse(text, attribution=True)
        self.assertNotIn("Invalid CI bug fields", bug_records.explain(text, error.exception, attribution=True))

    def test_invalid_optional_encoding_does_not_reject_the_core_report(self):
        self.bug["witness"] = evidence(actual=chr(0xD800))
        self.publish([self.bug])
        self.assertEqual(self.read()[0]["outcome"], "unknown")

    def test_discard_comparison_with_a_different_input(self):
        self.ci["base"] = "target"
        self.bug["witness"]["before"] = {"input": "wrong", "actual": "ack <= 3", "reached": True}
        self.publish([self.bug])
        self.assertEqual(self.read()[0]["outcome"], "unknown")

    def test_structured_after_requires_a_matching_reached_event(self):
        self.ci["base"] = "target"
        rows = []
        for i, after in enumerate(
            (
                {"reached": True, "actual": "ack > 3"},
                {"reached": False, "actual": "ack > 3"},
                {"reached": True, "actual": "ack > 3", "input": "other"},
                {"reached": True, "actual": "timeout"},
            )
        ):
            data = evidence(before={"reached": True, "actual": "ack <= 3"}, after=after)
            if i < 3:
                del data["actual"]
            rows.append(bug(name=str(i)) | {"witness": data})
        self.publish(rows)
        self.assertEqual([r["outcome"] for r in self.read()], ["passed", "unknown", "unknown", "unknown"])

    def test_old_trace_beats_an_agent_guess_about_the_same_bug(self):
        self.ci["base"] = "target"
        rows = []
        for i, (old, reached, actual) in enumerate(
            [("pass", False, "fine"), ("reproduced", True, "other timeout"), ("reproduced", None, "ack > 3")]
        ):
            witness = evidence(before={"reached": reached, "actual": actual})
            row = bug(name=str(i)) | {"witness": witness}
            row["test"]["old"] = old
            rows.append(row)
        self.publish(rows)
        self.assertEqual([r["outcome"] for r in self.read()], ["missed", "different", "unknown"])
