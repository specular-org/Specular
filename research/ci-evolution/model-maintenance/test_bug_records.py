"""CI results are decisions about a change, not a copy of a workflow exit code."""

import importlib.util
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import bug_records as records

FIXED = {"handle:zero": {"name": "handle(1,0)", "new": "pass"}}
FIXED_TWO = {"handle:zero": {"name": "handle(2,0)", "new": "pass"}}


def bug(origin="INTRODUCED", proof="new_only", key="handle:zero", name="handle(1,0)"):
    finding = {
        "key": key,
        "title": "Zero count crashes",
        "origin": origin,
        "detail": "service.py:4: handle(1, 0) reached division by zero.",
    }
    if proof != "unverified":
        old = {"new_only": "pass", "new_feature": "absent", "both": "reproduced"}[proof]
        finding["test"] = {"name": name, "old": old, "new": "reproduced"}
    return finding


class BugRecordsTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.ci = self.root / "ci"
        self.count = 0

    def publish(
        self, bugs, *, base="a", revision="b", pr=None, target=None, fixed=None, review=False, incomplete=False
    ):
        self.count += 1
        run = self.root / f"run-{self.count}"
        run.mkdir()
        context = records.context(self.ci, base, revision, pr, target)
        report = records.parse(json.dumps({"bugs": bugs, "fixed": fixed or {}}))
        records.begin(run, context)
        records.publish(run, context, report, review=review, incomplete=incomplete)
        return json.loads((run / "ci-bugs.json").read_text())

    def test_first_reproduction_blocks_a_pr_unless_the_bug_is_older(self):
        for pr, (origin, proof, expected) in enumerate(
            [
                ("INTRODUCED", "new_only", "FAIL"),
                ("NEWLY_EXPOSED", "new_only", "FAIL"),
                ("INTRODUCED", "new_feature", "FAIL"),
                ("INTRODUCED", "unverified", "WARNING"),
                ("UNKNOWN", "unverified", "WARNING"),
                ("UNKNOWN", "both", "FAIL"),
                ("NEWLY_EXPOSED", "new_feature", "FAIL"),
                # The bug is in the target branch too.
                ("PRE_EXISTING", "both", "WARNING"),
                # The claim does not agree with the test.
                ("PRE_EXISTING", "new_only", "FAIL"),
            ],
            1,
        ):
            with self.subTest(origin=origin, proof=proof):
                base = f"base-{pr}"
                result = self.publish([bug(origin, proof)], pr=pr, revision=f"head-{pr}", base=base, target=base)
                self.assertEqual(result["verdict"], expected)

    def test_older_bug_of_a_pr_still_has_to_be_seen_on_the_branch(self):
        old = bug("PRE_EXISTING", "both")
        for revision in ("b", "push"):
            result = self.publish([old], pr=1, target="a", revision=revision)
            self.assertEqual((result["verdict"], result["bugs"][0]["reported_before"]), ("WARNING", False))
        self.assertEqual(self.publish([old], revision="branch")["verdict"], "FAIL")

    def test_bug_that_was_fixed_on_the_branch_blocks_a_pr_that_has_it_again(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([], fixed=FIXED)
        # The report calls it older, but the last check of the target branch found it fixed.
        again = self.publish([bug("PRE_EXISTING", "both")], base="b", pr=1, target="b", revision="head")
        self.assertEqual(again["verdict"], "FAIL")

    def test_pr_failures_stay_private_even_for_identical_revisions(self):
        old = bug("UNKNOWN", "both")
        for pr in (1, 2):
            self.assertEqual(self.publish([], pr=pr, target="a")["verdict"], "PASS")
            first = self.publish([old], pr=pr, target="a")
            self.assertEqual(first["verdict"], "FAIL")
            self.assertEqual(self.publish([], pr=pr, target="a", revision="push")["verdict"], "FAIL")
        self.assertEqual(self.publish([], pr=1, target="a", revision="fix", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], pr=2, target="a", revision="fix")["verdict"], "FAIL")
        self.assertEqual(self.publish([old])["verdict"], "FAIL")

    def test_target_report_then_recurrence(self):
        old = bug("PRE_EXISTING", "both")
        first = self.publish([old])
        self.assertEqual(first["verdict"], "FAIL")
        for pr in (1, None):
            result = self.publish([old], base="b", revision="c", pr=pr, target="b" if pr else None)
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual(result["bugs"][0]["id"], first["bugs"][0]["id"])
        self.assertEqual(self.publish([], base="c", revision="d", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([old], base="d", revision="e")["verdict"], "FAIL")

    def test_reusing_an_affected_revision_after_an_unrelated_update_is_not_a_recurrence(self):
        old = bug("PRE_EXISTING", "both")
        self.assertEqual(self.publish([old])["verdict"], "FAIL")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")
        self.assertEqual(self.publish([old], base="c", revision="b")["verdict"], "WARNING")

    def test_known_bug_and_unverified_first_report_are_distinct_warnings(self):
        old = bug("PRE_EXISTING", "both")
        first = self.publish([old])
        self.assertFalse(first["bugs"][0]["reported_before"])
        suspected = bug("UNKNOWN", "unverified", key="other")
        result = self.publish([old, suspected], base="b", revision="next", pr=2, target="b")
        self.assertEqual(result["verdict"], "WARNING")
        by_id = {row["id"]: row for row in result["bugs"]}
        self.assertTrue(by_id.pop(first["bugs"][0]["id"])["reported_before"])
        self.assertFalse(by_id.popitem()[1]["reported_before"])

    def test_changed_risk_and_uncertain_matches_count_as_new(self):
        old = bug("PRE_EXISTING", "both")
        self.publish([old])
        for pr, (match, origin) in enumerate((("easier", "PRE_EXISTING"), ("uncertain", "UNKNOWN")), 1):
            opts = dict(pr=pr, base="b", target="b")
            result = self.publish([dict(old, match=match, origin=origin)], revision="c", **opts)
            self.assertEqual(result["verdict"], "FAIL")
            self.assertFalse(result["bugs"][0]["reported_before"])
            self.assertEqual(self.publish([old], revision="d", **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([old], base="b", revision="c", pr=3, target="b")["verdict"], "WARNING")

    def test_reported_key_warns_regardless_of_input_or_old_test_result(self):
        for first in (bug(), bug("UNKNOWN", "unverified")):
            self.ci = self.root / first["origin"]
            original = self.publish([first])["bugs"][0]
            for pr, name in enumerate(("handle(2,0)", "handle(1, 0)"), 1):
                with self.subTest(first=first, name=name):
                    result = self.publish([bug(name=name)], base="b", revision="c", pr=pr, target="b")
                    self.assertEqual(result["verdict"], "WARNING")
                    (finding,) = result["bugs"]
                    self.assertEqual(finding["id"], original["id"])
                    self.assertTrue(finding["reported_before"])
                    self.assertEqual(finding["test"]["name"], name)

    def test_changed_input_does_not_clear_a_blocking_key(self):
        self.publish([bug()], base="z", revision="a")
        opts = dict(pr=1, target="a")
        other = bug(name="handle(2,0)")
        self.assertEqual(self.publish([dict(other, match="easier")], **opts)["verdict"], "FAIL")
        result = self.publish([bug()], revision="c", fixed=FIXED_TWO, **opts)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(result["bugs"][0]["reported_before"])
        self.assertEqual(self.publish([], revision="d", **opts)["verdict"], "FAIL")

    def test_reusing_a_head_must_not_combine_a_stale_pass_with_a_new_fix(self):
        self.publish([bug()], base="z", revision="a")
        opts = dict(pr=1, target="a")
        self.assertEqual(self.publish([], revision="h", fixed=FIXED, **opts)["verdict"], "PASS")
        both = [bug(), bug(name="handle(2,0)")]
        self.assertEqual(self.publish(both, revision="j", **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([], revision="h", fixed=FIXED_TWO, **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([], revision="h", fixed=FIXED, **opts)["verdict"], "PASS")

    def test_partial_pr_fixes_do_not_make_a_known_key_new(self):
        self.publish([bug(), bug(name="handle(2,0)")], base="z", revision="a")
        opts = dict(pr=1, target="a")
        for revision, fixed in (("b", FIXED), ("c", FIXED_TWO)):
            self.assertEqual(self.publish([], revision=revision, fixed=fixed, **opts)["verdict"], "WARNING")
        result = self.publish([bug()], revision="d", **opts)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertTrue(result["bugs"][0]["reported_before"])

    def test_reproduction_after_all_inputs_fixed_on_one_pr_head_is_new(self):
        self.publish([bug(), bug(name="handle(2,0)")], base="z", revision="a")
        opts = dict(pr=1, target="a")
        self.assertEqual(self.publish([], fixed=FIXED, **opts)["verdict"], "WARNING")
        self.assertEqual(self.publish([], fixed=FIXED_TWO, **opts)["verdict"], "PASS")
        self.publish([], revision="quiet", **opts)
        result = self.publish([bug(name="handle(3,0)")], revision="back", **opts)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(result["bugs"][0]["reported_before"])

    def test_uncertain_inference_is_new_but_does_not_fail(self):
        self.publish([bug()])
        suspected = dict(bug("UNKNOWN", "unverified"), match="uncertain")
        result = self.publish([suspected], base="b", revision="c", pr=4, target="b")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertFalse(result["bugs"][0]["reported_before"])

    def test_known_trigger_fixed_on_a_pr_and_then_reintroduced(self):
        self.publish([bug()], base="z", revision="a")
        opts = {"pr": 1, "target": "a"}
        self.assertEqual(self.publish([], fixed=FIXED, **opts)["verdict"], "PASS")
        self.publish([], revision="intermediate", **opts)
        result = self.publish([bug("PRE_EXISTING", "both")], revision="back", **opts)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(result["bugs"][0]["reported_before"])
        self.assertEqual(self.publish([], revision="again", **opts)["verdict"], "FAIL")

    def test_returning_to_a_reproduced_warning_after_a_fix_is_a_recurrence(self):
        old = bug("PRE_EXISTING", "both")
        for pr in (1, None):
            for silent in (False, True):
                with self.subTest(pr=pr, silent=silent):
                    self.ci = self.root / f"return-{pr}-{silent}"
                    self.publish([bug()], base="z", revision="a")
                    opts = dict(pr=pr, target="a" if pr else None)
                    self.assertEqual(self.publish([old], revision="h1", **opts)["verdict"], "WARNING")
                    fixed = self.publish([], base="a" if pr else "h1", revision="good", fixed=FIXED, **opts)
                    self.assertEqual(fixed["verdict"], "PASS")
                    back = dict(base="a" if pr else "good", revision="h1", **opts)
                    cached = self.publish([], **back) if silent else None
                    result = self.publish([old], **back)
                    self.assertEqual(result["verdict"], "FAIL")
                    self.assertFalse(result["bugs"][0]["reported_before"])
                    if silent:
                        self.assertEqual(cached["verdict"], "FAIL")
                        self.assertFalse(cached["bugs"][0]["reported_before"])

    def test_branch_fix_only_blocks_a_reproduced_pr_head_against_the_updated_target(self):
        for target, head, expected in (
            ("b", "head", "FAIL"),
            ("skipped", "head", "FAIL"),
            ("z", "head", "WARNING"),  # Checked before the bug appeared.
            ("b", "next", "WARNING"),  # No test on this head.
        ):
            with self.subTest(target=target, head=head):
                self.ci = self.root / f"{target}-{head}"
                self.publish([bug()], base="z", revision="a")
                first = self.publish([bug()], pr=1, target="a", revision="head")
                self.assertEqual(first["verdict"], "WARNING")
                self.assertEqual(self.publish([], fixed=FIXED)["verdict"], "PASS")
                result = self.publish([], base=target, pr=1, target=target, revision=head)
                self.assertEqual(result["verdict"], expected)
                self.assertEqual("test" in result["bugs"][0], head == "head")

    def test_only_new_code_needs_a_real_reproduction(self):
        finding = bug("UNKNOWN")
        finding["test"]["old"] = "unknown"
        self.assertEqual(self.publish([finding])["verdict"], "FAIL")
        self.assertEqual(self.publish([finding], base="b", revision="c")["verdict"], "WARNING")

    def test_merge_requires_the_latest_checked_pr_and_matching_base(self):
        first = self.publish([bug()], pr=1, target="a")
        self.publish([], pr=1, target="a", revision="push")
        for pr, base, head in [(2, "a", "push"), (1, "a", "b"), (1, "other", "push")]:
            with self.assertRaises(ValueError):
                records.record_merge(self.ci, pr, base, head)
        self.assertEqual(self.publish([], base="push", revision="c", pr=2, target="push")["verdict"], "PASS")
        records.record_merge(self.ci, 1, "a", "push")
        result = self.publish([bug("PRE_EXISTING", "both")], base="push", revision="d", pr=3, target="push")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(result["bugs"][0]["id"], first["bugs"][0]["id"])
        self.assertEqual(self.publish([], base="docs", revision="e")["verdict"], "WARNING")

    def test_moved_merge_still_requires_a_verified_complete_pr_check(self):
        self.publish([bug()], pr=1, target="a", incomplete=True)
        self.publish([], revision="newer")
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 1, "a", "b")
        # A PR checked against an older target merges after the branch moved:
        # the branch checks the merged code instead of reusing the PR result.
        self.publish([bug()], pr=1, target="wrong")
        self.publish([], base="newer", revision="current")
        self.assertFalse(records.record_merge(self.ci, 1, "current", "b"))
        self.publish([bug()], pr=1, base="current", revision="head", target="current")
        self.publish([], base="current", revision="tip")
        for pr, base, head in [(1, "other", "head"), (1, "tip", "old"), (2, "tip", "head")]:
            with self.assertRaises(ValueError):
                records.record_merge(self.ci, pr, base, "landed", pr_revision=head)
        records.begin(self.root, records.context(self.ci, "tip", "next", None, None))
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 1, "tip", "head")

    def test_merge_after_an_unfinished_pr_check_carries_the_last_complete_check(self):
        for stop in ("stopped", "incomplete", "tlc-timeout"):
            with self.subTest(stop=stop):
                self.ci = self.root / f"ci-{stop}"
                self.publish([bug()], pr=1, target="a")
                first = records.last_complete_check(self.ci, 1)
                self.assertEqual(first["revision"], "b")
                # The next push's check does not finish: it stops, fails a required check, or TLC times out.
                run = self.root / f"stopped-{stop}"
                run.mkdir()
                context = records.context(self.ci, "a", "push", 1, "a")
                records.begin(run, context)
                if stop != "stopped":
                    flags = {"incomplete": True} if stop == "incomplete" else {"tlc_incomplete": True}
                    records.publish(run, context, records.parse('{"bugs": []}'), review=False, **flags)
                self.assertEqual(records.last_complete_check(self.ci, 1), first)
                self.assertFalse(records.record_merge(self.ci, 1, "a", "merged", pr_revision="b"))
                self.assertIsNone(records.last_complete_check(self.ci, 1))
                result = self.publish([bug("PRE_EXISTING", "both")], revision="merged")
                self.assertEqual(result["verdict"], "WARNING")
                self.assertTrue(result["bugs"][0]["reported_before"])

    def test_merge_records_only_a_complete_check_of_the_merged_pr(self):
        self.assertIsNone(records.last_complete_check(self.ci, 1))
        self.publish([bug()], pr=1, target="a", incomplete=True)
        self.assertIsNone(records.last_complete_check(self.ci, 1))
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 1, "a", "merged", pr_revision="b")
        # A later complete check replaces the earlier one; the merge cannot record the older revision.
        self.publish([bug()], pr=1, target="a")
        self.publish([], pr=1, target="a", revision="push")
        self.assertEqual(records.last_complete_check(self.ci, 1)["revision"], "push")
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 1, "a", "merged", pr_revision="b")

    def test_merge_against_latest_incomplete_branch_carries_reports_without_promoting(self):
        for base, landed in (("b", "head"), ("b", "merged"), ("docs", "head")):
            with self.subTest(base=base, landed=landed):
                self.ci = self.root / f"{base}-{landed}"
                self.publish([], base="z", revision="a")
                ci = records.context(self.ci, "a", "b", None, None)
                records.begin(self.root, ci)
                records.publish(self.root, ci, {"bugs": [bug()]}, review=True, tlc_incomplete=True)
                inferred = bug("UNKNOWN", "unverified", key="merged")
                result = self.publish([inferred], base=base, revision="head", pr=1, target=base, fixed=FIXED)
                self.assertEqual(result["verdict"], "WARNING")
                records.record_merge(self.ci, 1, base, landed, pr_revision="head")
                with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
                    self.assertEqual(records._load(db, "branch-tip"), "rev:a")
                    self.assertFalse(records._checked(db, "rev:" + landed))
                expected = {"handle:zero": "handle(1,0)", "merged": None}
                self.assertEqual(records.prior(records.context(self.ci, base, landed, None, None)), expected)
                result = self.publish([bug(key="merged")], base=base, revision=landed)
                self.assertEqual(result["verdict"], "WARNING")
                self.assertEqual(len(result["bugs"]), 2)

    def test_a_second_merge_does_not_settle_an_unfinished_branch_check(self):
        self.publish([], base="z", revision="a")
        self.publish([bug()], incomplete=True)
        self.publish([bug("UNKNOWN", "unverified", key="merged")], base="b", revision="h", pr=1, target="b")
        records.record_merge(self.ci, 1, "b", "h")
        self.publish([], base="h", revision="i", pr=2, target="h", fixed=FIXED)
        records.record_merge(self.ci, 2, "h", "i")
        pending = records.prior(records.context(self.ci, "i", "next", 3, "i"))
        self.assertEqual(pending, {"merged": None, "handle:zero": "handle(1,0)"})
        result = self.publish([], base="b", revision="i", fixed=FIXED)
        self.assertEqual(len(result["bugs"]), 1)
        self.assertNotIn("warnings", result)

    def test_incomplete_branch_rejects_new_pr_checks_against_older_snapshots(self):
        self.publish([], base="z", revision="a")
        self.publish([bug()], incomplete=True)
        self.publish([], base="a", revision="head", pr=1, target="a")
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 1, "a", "head")
        self.publish([], base="b", revision="c", incomplete=True)
        self.publish([], base="b", revision="head", pr=2, target="b")
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 2, "b", "head")

    def test_pr_checked_before_incomplete_branch_move_accepts_original_or_current_base(self):
        for base in ("a", "b"):
            with self.subTest(base=base):
                self.ci = self.root / base
                self.publish([], base="z", revision="a")
                self.publish([bug(key="merged")], pr=1, target="a", revision="head")
                self.publish([bug()], incomplete=True)
                records.record_merge(self.ci, 1, base, "head")
                prior = records.prior(records.context(self.ci, "b", "head", None, None))
                self.assertEqual(set(prior), {"handle:zero", "merged"})

    def test_moved_merge_carries_only_open_pr_observations_without_moving_branch_tip(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([bug(key="private")], revision="private", pr=2, target="a")
        self.publish([bug(key="merged"), bug(key="closed")], pr=1, target="a")
        self.publish([], pr=1, target="a", revision="head", fixed={**FIXED, "closed": FIXED["handle:zero"]})
        self.publish([bug(key="main")], revision="newer")
        records.record_merge(self.ci, 1, "a", "head")
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 1, "a", "head")
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            self.assertEqual(records._load(db, "branch-tip"), "rev:newer")
            self.assertFalse(records._checked(db, "rev:head"))
            self.assertEqual(set(records._rows(db, "rev:newer")), {"main", "handle:zero"})
        for base in ("newer", "docs"):
            ci = records.context(self.ci, base, "next", 3, base)
            self.assertEqual(set(records.prior(ci)), {"merged", "main", "handle:zero"})
        result = self.publish([bug(key="merged")], base="newer", revision="landed")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertTrue(all(row["reported_before"] for row in result["bugs"]))
        self.assertEqual(len(self.publish([], base="landed", revision="later")["bugs"]), 3)

    def test_changed_merge_tree_requires_a_check_and_counts_by_key(self):
        self.publish([bug()], pr=1, target="a")
        self.publish([bug(key="main")], revision="newer")
        records.record_merge(self.ci, 1, "newer", "landed", pr_revision="b")
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            self.assertEqual(records._load(db, "branch-tip"), "rev:newer")
            self.assertFalse(records._checked(db, "rev:landed"))
        result = self.publish([bug(name="handle(2,0)")], base="newer", revision="landed")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(len(result["bugs"]), 2)
        self.assertTrue(all(row["reported_before"] for row in result["bugs"]))
        self.assertEqual(self.publish([bug(key="brand-new")], base="landed", revision="later")["verdict"], "FAIL")

    def test_moved_merge_cannot_reopen_a_newer_branch_fix_after_more_updates(self):
        self.publish([bug()], pr=1, target="a")
        self.publish([bug()], revision="found")
        self.publish([], base="found", revision="fixed", fixed=FIXED)
        self.publish([], base="fixed", revision="later")
        records.record_merge(self.ci, 1, "later", "b")
        self.assertEqual(self.publish([], base="later", revision="landed")["verdict"], "PASS")
        self.assertEqual(self.publish([bug()], base="landed", revision="back")["verdict"], "FAIL")

    def test_batch_fix_of_an_incomplete_finding_supersedes_an_older_pr(self):
        self.publish([], base="z", revision="a")
        self.publish([bug()], pr=1, target="a", revision="head")
        self.publish([bug()], incomplete=True)
        self.assertEqual(self.publish([], revision="c", fixed=FIXED)["verdict"], "PASS")
        records.record_merge(self.ci, 1, "a", "landed", pr_revision="head")
        self.assertEqual(self.publish([bug()], base="c", revision="landed")["verdict"], "FAIL")

    def test_retry_of_an_unfinished_branch_check_cannot_downgrade_a_failure(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                self.ci = self.root / f"retry-{pending}"
                self.publish([] if pending else [bug()], base="z", revision="a")
                if pending:
                    self.publish([], pr=1, target="a", revision="head")
                    records.record_merge(self.ci, 1, "a", "b", pr_revision="head")
                finding = bug() if pending else dict(bug(name="handle(2,0)"), match="easier")
                ci = records.context(self.ci, "a", "b", None, None)
                records.begin(self.root, ci)
                first = records.publish(self.root, ci, {"bugs": [finding]}, review=True, tlc_incomplete=True)
                self.assertEqual(first["verdict"], "FAIL")
                self.assertEqual(self.publish([])["verdict"], "FAIL")
                self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

    def test_reusing_a_warning_cannot_backdate_a_reproduction_after_a_branch_fix(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([bug()], pr=1, target="a", revision="h1")
        self.publish([], revision="b", fixed=FIXED)
        self.publish([bug()], base="b", pr=1, target="b", revision="h2")
        self.assertEqual(self.publish([], base="b", pr=1, target="b", revision="h1")["verdict"], "FAIL")
        records.record_merge(self.ci, 1, "b", "h1")
        self.assertEqual(self.publish([], base="h1", revision="c")["verdict"], "WARNING")

    def test_returning_to_a_warning_then_a_pass_cannot_clear_a_later_failure(self):
        self.publish([bug()], base="z", revision="a")
        opts = {"pr": 1, "target": "a"}
        self.publish([bug()], revision="warning", **opts)
        self.publish([], revision="pass", fixed=FIXED, **opts)
        self.publish([bug()], revision="failure", **opts)
        for revision in ("warning", "pass"):
            self.assertEqual(self.publish([], revision=revision, **opts)["verdict"], "FAIL")

    def test_merged_recurrence_on_the_same_tested_tree_does_not_disappear(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a", revision="head")
        self.publish([], revision="b", fixed=FIXED)
        recurrence = self.publish([], pr=1, base="b", target="b", revision="head")
        self.assertEqual(recurrence["verdict"], "FAIL")
        records.record_merge(self.ci, 1, "b", "head")
        self.assertEqual(self.publish([], base="head", revision="later")["verdict"], "WARNING")

    def test_silent_pr_push_cannot_refresh_a_report_that_main_fixed(self):
        for landed in ("h2", "merge"):
            with self.subTest(landed=landed):
                self.ci = self.root / landed
                self.publish([bug()], base="z", revision="a")
                self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a", revision="h1")
                self.publish([], revision="b", fixed=FIXED)
                self.publish([], pr=1, base="b", target="b", revision="h2")
                records.record_merge(self.ci, 1, "b", landed, pr_revision="h2")
                self.assertEqual(self.publish([bug()], base="b", revision=landed)["verdict"], "FAIL")

    def test_moved_merge_does_not_restore_a_trigger_fixed_on_either_side(self):
        self.publish([bug(), bug(name="handle(2,0)")], base="z", revision="a")
        self.publish([bug(), bug(name="handle(3,0)")], pr=1, target="a")
        third = {"handle:zero": {"name": "handle(3,0)", "new": "pass"}}
        self.publish([], pr=1, target="a", revision="head", fixed=third)
        self.publish([], base="a", revision="newer", fixed=FIXED)
        self.publish([], base="newer", revision="later")
        records.record_merge(self.ci, 1, "later", "head")
        self.assertEqual(self.publish([], base="later", revision="landed", fixed=FIXED_TWO)["verdict"], "PASS")

    def test_branch_batch_starting_before_the_move_includes_pending_merges(self):
        self.publish([bug()], pr=1, target="a")
        self.publish([bug(key="newer")], revision="newer")
        records.record_merge(self.ci, 1, "a", "b")
        self.assertEqual(self.publish([], pr=2, target="a", revision="unrelated")["verdict"], "PASS")
        self.assertEqual(self.publish([bug()], revision="batch")["verdict"], "WARNING")
        self.assertEqual(len(self.publish([], base="batch", revision="next")["bugs"]), 2)

    def test_moved_merge_without_reports_cannot_restore_inherited_warnings_on_a_batch(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([], pr=1, target="a")
        self.publish([bug(key="newer")], revision="newer", fixed=FIXED)
        records.record_merge(self.ci, 1, "a", "b")
        self.assertEqual(records.prior(records.context(self.ci, "a", "batch", None, None)), {"newer": "handle(1,0)"})
        for _ in range(2):
            result = self.publish([], base="a", revision="batch")
            self.assertEqual(len(result["bugs"]), 1)
        self.assertEqual(self.publish([bug()], base="a", revision="batch")["verdict"], "FAIL")

    def test_changed_tree_after_skips_accepts_a_fresh_report_of_a_previously_fixed_bug(self):
        self.publish([bug()], base="z", revision="old")
        self.publish([], base="old", revision="a", fixed=FIXED)
        self.publish([bug()], pr=1, target="a")
        records.record_merge(self.ci, 1, "a", "landed", pr_revision="b")
        self.assertEqual(self.publish([bug()], base="docs", revision="landed")["verdict"], "WARNING")

    def test_merge_cannot_replace_a_newer_report_or_reopen_a_fix(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([], pr=1, target="a", fixed=FIXED)
        self.publish([bug("PRE_EXISTING", "both"), bug(key="unrelated")], pr=2, target="a", revision="other")
        records.record_merge(self.ci, 1, "a", "b")
        records.record_merge(self.ci, 2, "a", "other")
        self.assertEqual(records.prior(records.context(self.ci, "b", "c", None, None)), {"unrelated": "handle(1,0)"})
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")
        self.assertEqual(self.publish([bug()], base="c", revision="d")["verdict"], "FAIL")

    def test_a_previous_warning_on_a_reused_head_cannot_clear_a_later_failure(self):
        self.publish([bug()], base="z", revision="a")
        old = bug("PRE_EXISTING", "both")
        opts = {"pr": 1, "target": "a"}
        self.assertEqual(self.publish([old], **opts)["verdict"], "WARNING")
        self.assertEqual(self.publish([dict(old, match="easier")], revision="c", **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([], **opts)["verdict"], "FAIL")

    def test_a_previous_fix_on_a_reused_head_cannot_clear_a_later_failure(self):
        self.publish([bug()], base="z", revision="a")
        opts = dict(pr=1, target="a")
        self.assertEqual(self.publish([], fixed=FIXED, **opts)["verdict"], "PASS")
        self.assertEqual(self.publish([bug()], revision="c", **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([], **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([], fixed=FIXED, **opts)["verdict"], "PASS")

    def test_checked_branch_snapshot_cannot_be_overwritten_by_a_stale_pr(self):
        self.publish([], base="z", revision="a")
        self.publish([bug()], base="a", revision="newer")
        self.publish([], base="a", revision="head", pr=1, target="a")
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 1, "a", "head")
        self.assertEqual(self.publish([], base="docs", revision="next")["verdict"], "WARNING")

    def test_unmerged_bug_retained_but_not_inherited_by_unrelated_pr(self):
        first = self.publish([bug()], pr=1, target="a")
        self.assertEqual(self.publish([], pr=2, revision="other", target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([], revision="c")["verdict"], "PASS")
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            row = db.execute("SELECT result FROM checks WHERE run_id = ?", (first["run_id"],)).fetchone()
        self.assertEqual(json.loads(row[0]), first)

    def test_pr_cannot_close_a_reported_bug_for_main(self):
        first = self.publish([bug("PRE_EXISTING", "both")], base="z", revision="a")
        fixed = FIXED
        self.assertEqual(self.publish([], pr=2, revision="fixed", target="a", fixed=fixed)["verdict"], "PASS")
        carried = self.publish([], revision="c")
        self.assertEqual(carried["verdict"], "WARNING")
        self.assertEqual(carried["bugs"][0]["id"], first["bugs"][0]["id"])
        self.assertEqual(self.publish([], base="c", revision="d", fixed=fixed)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="d", revision="e")["verdict"], "PASS")
        self.assertEqual(self.publish([bug()], base="e", revision="f")["verdict"], "FAIL")

    def test_pr_on_a_target_ahead_of_the_model_passes_and_blames_an_introduced_bug(self):
        self.assertEqual(self.publish([], pr=3, target="newer")["verdict"], "PASS")
        result = self.publish([bug()], pr=3, target="newer")
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["bugs"][0]["origin"], "INTRODUCED")

    def test_mixed_and_unfinished(self):
        self.assertEqual(self.publish([], review=True, pr=1, target="a")["verdict"], "WARNING")
        mixed = self.publish([bug("UNKNOWN", "unverified", "retry:twice"), bug()])
        self.assertEqual(mixed["verdict"], "FAIL")
        self.assertEqual(len(mixed["bugs"]), 2)

    def test_pr_on_a_target_ahead_of_the_model_is_reusable_after_the_merge(self):
        # The model is at a; the target moved to b without a check.
        self.publish([], base="z", revision="a")
        self.assertEqual(self.publish([bug()], pr=5, base="a", target="b", revision="c")["verdict"], "FAIL")
        self.assertEqual(self.publish([], pr=5, base="a", target="b", revision="d", fixed=FIXED)["verdict"], "PASS")
        self.assertTrue(records.record_merge(self.ci, 5, "a", "d"))
        self.assertEqual(self.publish([], base="d", revision="e")["verdict"], "PASS")

    def test_pr_checked_from_the_model_on_an_unfinished_target_is_reusable(self):
        self.publish([], base="z", revision="a")
        self.publish([bug()], base="a", revision="b", incomplete=True)
        # The PR check starts from the model at a and covers b as its target; the
        # bug the unfinished check reported on b stays open.
        self.assertEqual(self.publish([], pr=6, base="a", target="b", revision="c")["verdict"], "WARNING")
        self.assertTrue(records.record_merge(self.ci, 6, "a", "c"))
        self.assertEqual(self.publish([], base="c", revision="d", fixed=FIXED)["verdict"], "PASS")

    def test_pr_on_a_target_ahead_of_the_model_can_close_a_known_bug(self):
        # The branch reported the bug at a; its target then moved to b without a check.
        self.publish([bug()], base="z", revision="a")
        result = self.publish([], pr=4, base="a", target="b", revision="c", fixed=FIXED)
        self.assertEqual(result["verdict"], "PASS")
        self.assertNotIn("warnings", result)
        self.assertEqual(result["bugs"], [])

    def test_disagreement_about_old_code_only_affects_origin(self):
        for revision, first, second in [
            ("d", bug(), bug("PRE_EXISTING", "both")),
            ("f", bug("PRE_EXISTING", "both"), bug()),
        ]:
            self.ci = self.root / revision
            self.publish([first], revision=revision)
            result = self.publish([second], revision=revision)
            self.assertEqual(result["verdict"], "FAIL")
            self.assertEqual(result["bugs"][0]["origin"], "UNKNOWN")
            self.assertEqual(self.publish([bug()], revision=revision)["verdict"], "FAIL")
            self.assertEqual(self.publish([], revision=revision)["verdict"], "FAIL")

    def test_rechecks_and_new_pushes_keep_failure(self):
        for opts in ({"pr": 1, "target": "a"}, {}):
            with self.subTest(opts=opts):
                first = self.publish([bug()], **opts)
                self.assertEqual(self.publish([], **opts)["verdict"], "FAIL")
                self.assertEqual(self.publish([bug("UNKNOWN", "unverified")], **opts)["verdict"], "FAIL")
                if opts:
                    later = self.publish([], revision="c", **opts)
                    self.assertEqual(later["verdict"], "FAIL")
                    self.assertEqual(later["bugs"][0]["id"], first["bugs"][0]["id"])

    def test_pr_history_tracks_the_actual_base(self):
        self.publish([bug()])
        self.assertEqual(self.publish([], pr=2, revision="other", target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="b", revision="c", pr=3, target="b")["verdict"], "WARNING")

    def test_exact_revision_is_reusable_only_after_a_verified_merge(self):
        self.publish([bug()], pr=8, target="a")
        self.assertEqual(self.publish([], base="old", pr=8, target="a")["verdict"], "FAIL")
        with self.assertRaises(ValueError):
            records.record_merge(self.ci, 8, "a", "b")
        self.assertEqual(self.publish([], pr=8, target="a")["verdict"], "FAIL")
        records.record_merge(self.ci, 8, "a", "b")
        self.assertEqual(self.publish([])["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

    def test_recurrence_after_fix_survives_recheck(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c", fixed=FIXED)
        opts = dict(base="c", revision="d", pr=2, target="c")
        self.publish([bug("INTRODUCED", "unverified")], **opts)
        self.assertEqual(self.publish([], **opts)["verdict"], "WARNING")

    def test_reused_pr_excludes_late_discovery_by_another_pr(self):
        self.publish([], pr=1, target="a")
        self.publish([bug("PRE_EXISTING", "both")], pr=2, revision="x", target="a")
        records.record_merge(self.ci, 1, "a", "b")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "PASS")

    def test_unchecked_branch_commits_cannot_resolve_bugs(self):
        first = self.publish([bug()])
        carried = self.publish([], base="docs", revision="head", pr=17, target="docs")
        self.assertEqual(carried["verdict"], "WARNING")
        self.assertEqual(carried["bugs"][0]["id"], first["bugs"][0]["id"])
        self.assertEqual(self.publish([], base="docs", revision="fixed", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="more-docs", revision="next")["verdict"], "PASS")

    def test_unchecked_branch_does_not_inherit_a_rejected_pr(self):
        self.publish([bug()], pr=17, target="a")
        self.assertEqual(self.publish([], base="docs", revision="other", pr=18, target="docs")["verdict"], "PASS")

    def test_late_pr_cannot_replace_branch_tip(self):
        self.publish([bug()])
        self.assertEqual(self.publish([], pr=3, target="a", revision="x")["verdict"], "PASS")
        result = self.publish([], base="docs", revision="y", pr=4, target="docs")
        self.assertEqual(result["verdict"], "WARNING")

    def test_pr_does_not_freeze_skipped_base(self):
        self.publish([], base="docs", revision="x", pr=1, target="docs")
        self.publish([bug()])
        result = self.publish([], base="docs", revision="y", pr=2, target="docs")
        self.assertEqual(result["verdict"], "WARNING")

    def test_late_unmerged_evidence_cannot_reach_descendants(self):
        self.publish([])
        self.publish([], base="b", revision="c")
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a", revision="x")
        for base in ("b", "c", "docs"):
            self.assertEqual(self.publish([], base=base, revision="p-" + base, pr=2, target=base)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="c", revision="d")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="d", revision="e")["verdict"], "PASS")

    def test_incomplete_reproduction_supersedes_a_previous_fix(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([], fixed=FIXED)
        self.publish([bug()], incomplete=True)
        self.assertEqual(self.publish([])["verdict"], "FAIL")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

    def test_no_failure_outcomes_agree(self):
        for i, proofs in enumerate([("new_only", "new_feature"), ("new_feature", "new_only")]):
            self.ci = self.root / f"history-{i}"
            for proof in proofs:
                result = self.publish([bug(proof=proof)], base=f"old-{i}", revision=f"new-{i}")
                self.assertEqual(result["verdict"], "FAIL")

    def test_branch_fix_supersedes_pr_on_same_tree(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([], pr=1, target="a")
        self.assertEqual(self.publish([], fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "PASS")

    def test_inferred_origin_cannot_promote_a_pr_bug_to_main(self):
        self.publish([bug()], pr=1, target="a")
        self.publish([bug("PRE_EXISTING", "unverified")], revision="c", pr=1, target="a")
        self.assertEqual(self.publish([], revision="d", pr=2, target="a")["verdict"], "PASS")

    def test_feature_removed_is_a_fix(self):
        self.publish([bug()])
        removed = {"handle:zero": {"name": "handle(1,0)", "new": "absent"}}
        self.assertEqual(self.publish([], base="b", revision="c", fixed=removed)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="c", revision="d")["verdict"], "PASS")

    def test_passing_unrelated_test_cannot_close_an_inferred_bug(self):
        self.publish([bug("UNKNOWN", "unverified")])
        result = self.publish([], base="b", revision="c", fixed=FIXED)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(len(result["bugs"]), 1)

    def test_first_pr_cannot_establish_an_old_bug_for_the_branch(self):
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a")
        self.assertEqual(self.publish([], base="docs", revision="c", pr=2, target="docs")["verdict"], "PASS")

    def test_new_baseline_evidence_on_skipped_commit_reaches_next_skipped_commit(self):
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="docs", revision="x", pr=2, target="docs")
        records.record_merge(self.ci, 2, "docs", "x")
        result = self.publish([], base="docs2", revision="y", pr=3, target="docs2")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="docs2", revision="c", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="docs3", revision="d")["verdict"], "PASS")

    def test_fix_cannot_hide_different_reproduction_on_same_revision(self):
        self.publish([bug()])
        other = bug()
        other["test"]["name"] = "handle(2,0)"
        self.assertEqual(self.publish([other], base="b", revision="c")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="b", revision="c", fixed=FIXED)["verdict"], "WARNING")

    def test_incomplete_evidence_can_contradict_a_later_fix(self):
        self.publish([bug()], incomplete=True)
        self.assertEqual(self.publish([], fixed=FIXED)["verdict"], "FAIL")

    def test_incomplete_pr_keeps_reproduced_base_observations(self):
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a", incomplete=True)
        self.assertEqual(self.publish([], pr=2, target="a", revision="x")["verdict"], "PASS")
        self.assertEqual(self.publish([], pr=1, target="a", revision="x")["verdict"], "FAIL")

    def test_incomplete_branch_reproduction_reaches_skipped_and_batched_checks(self):
        self.publish([])
        ci = records.context(self.ci, "b", "c", None, None)
        records.begin(self.root, ci)
        result = records.publish(self.root, ci, {"bugs": [bug()]}, review=True, tlc_incomplete=True)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(self.publish([], base="b", revision="x", pr=1, target="b")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="docs", revision="y", pr=2, target="docs")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="b", revision="d")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="d", revision="e", fixed=FIXED)["verdict"], "PASS")

    def test_reporting_two_inputs_together_or_separately_has_the_same_effect(self):
        one, two = bug(), bug(name="handle(2,0)")
        for i, turns in enumerate(([[one, two]], [[two, one]], [[one], [two]], [[two], [one]]), 1):
            with self.subTest(turns=turns):
                self.ci = self.root / f"journal-{i}"
                opts = {"pr": 1, "target": "a"}
                for turn in turns:
                    first = self.publish(turn, **opts)
                self.assertEqual(first["verdict"], "FAIL")
                self.assertEqual(len(first["bugs"]), 1)
                self.assertEqual(first["bugs"][0]["test"]["name"], "handle(1,0)")
                partial = self.publish([], revision="c", fixed=FIXED, **opts)
                self.assertEqual(partial["verdict"], "FAIL")
                self.assertEqual(partial["bugs"][0]["id"], first["bugs"][0]["id"])
                self.assertEqual(
                    records.prior(records.context(self.ci, "a", "c", 1, "a")), {"handle:zero": "handle(2,0)"}
                )
                self.assertEqual(self.publish([], revision="d", fixed=FIXED_TWO, **opts)["verdict"], "FAIL")
                self.assertEqual(self.publish([], revision="d", fixed=FIXED, **opts)["verdict"], "PASS")

    def test_one_report_can_fix_a_sibling_and_reproduce_another_input(self):
        old = bug("PRE_EXISTING", "both")
        other = bug("PRE_EXISTING", "both", name="handle(2,0)")
        self.publish([old, other], base="z", revision="a")
        result = self.publish([other], revision="c", pr=2, target="a", fixed=FIXED)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertNotIn("warnings", result)
        ci = records.context(self.ci, "a", "c", 2, "a")
        self.assertEqual(records.prior(ci), {"handle:zero": "handle(2,0)"})

    def test_old_and_new_inputs_count_as_one_pre_existing_bug(self):
        old = dict(bug("PRE_EXISTING", "both"), match="easier")
        new = bug("NEWLY_EXPOSED", name="handle(2,0)")
        findings = [old, new]
        result = self.publish(findings, pr=1, target="a")
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual([b["test"] for b in result["bugs"]], [old["test"]])
        self.assertEqual(records.prior(records.context(self.ci, "a", "x", 2, "a")), {})
        for text in (records.markdown({"bugs": findings}), (self.root / "run-1/bugs.md").read_text()):
            self.assertIn("NEWLY_EXPOSED: 0", text)
            self.assertIn("PRE_EXISTING: 1", text)
            self.assertIn("handle(1,0)", text)
            self.assertIn("handle(2,0)", text)

    def test_fixed_trigger_does_not_close_a_new_inferred_finding(self):
        opts = {"pr": 1, "target": "a"}
        self.publish([bug()], **opts)
        suspected = dict(bug("UNKNOWN", "unverified"), detail="A different path still looks unsafe.")
        result = self.publish([suspected], revision="c", fixed=FIXED, **opts)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(result["bugs"][0]["detail"], suspected["detail"])
        self.assertEqual(records.prior(records.context(self.ci, "a", "d", 1, "a")), {"handle:zero": None})
        self.assertEqual(self.publish([], revision="d", **opts)["verdict"], "WARNING")

    def test_reusing_a_passing_tree_cannot_clear_a_different_suspected_path(self):
        self.publish([bug()])
        self.publish([], base="b", revision="p", pr=1, target="b", fixed=FIXED)
        suspected = dict(bug("UNKNOWN", "unverified"), detail="A different path still looks unsafe.")
        self.publish([suspected], base="b", revision="c", fixed=FIXED)
        result = self.publish([], base="c", revision="p", pr=1, target="c")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="c", revision="p")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="p", revision="q")["verdict"], "WARNING")

    def test_fixing_a_pr_input_keeps_an_unverified_base_warning_on_both_checks(self):
        self.publish([bug("UNKNOWN", "unverified")], base="z", revision="a")
        self.publish([bug("NEWLY_EXPOSED")], pr=1, target="a")
        for fixed in (FIXED, None):
            result = self.publish([], revision="c", pr=1, target="a", fixed=fixed)
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual(result["bugs"][0]["origin"], "PRE_EXISTING")
            self.assertNotIn("test", result["bugs"][0])

    def test_matching_fix_replaces_an_earlier_inference_on_the_same_tree(self):
        self.publish([bug("UNKNOWN", "unverified")], pr=1, target="a")
        self.publish([bug("PRE_EXISTING", "both")], base="z", revision="a")
        self.assertEqual(self.publish([], pr=1, target="a", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], pr=1, target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([])["verdict"], "WARNING")

    def test_new_inference_cannot_hide_an_unresolved_failure(self):
        opts = {"pr": 1, "target": "a"}
        first = self.publish([bug()], **opts)
        fresh = dict(
            bug("INTRODUCED", "unverified"), title="New location", detail="service.py:42 still divides by zero."
        )
        result = self.publish([fresh], revision="c", **opts)
        self.assertEqual(result["verdict"], "FAIL")
        (finding,) = result["bugs"]
        self.assertEqual(finding["id"], first["bugs"][0]["id"])
        self.assertNotIn("test", finding)
        self.assertIn("handle(1,0)", finding["detail"])
        self.assertEqual(self.publish([], revision="d", fixed=FIXED, **opts)["verdict"], "PASS")

    def test_retargeting_does_not_clear_a_pr_failure(self):
        self.publish([bug()], pr=1, target="a")
        self.publish([bug()], revision="main")
        for _ in range(2):
            result = self.publish([], base="main", revision="c", pr=1, target="main")
            self.assertEqual(result["verdict"], "FAIL")
            self.assertEqual(result["bugs"][0]["origin"], "UNKNOWN")

    def test_old_bug_reproduced_on_the_pr_is_not_just_an_inherited_warning(self):
        old = bug("PRE_EXISTING", "both")
        self.publish([old, bug(name="handle(2,0)")], pr=1, revision="head", target="a")
        self.publish([], pr=2, revision="other", target="a")
        self.publish([], fixed=FIXED)
        result = self.publish([], base="b", revision="next", pr=1, target="b", fixed=FIXED_TWO)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(self.publish([], base="b", revision="clean", pr=2, target="b")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="b", revision="next", pr=1, target="b", fixed=FIXED)["verdict"], "PASS")

    def test_base_fix_does_not_settle_an_independent_pr_reproduction(self):
        self.publish([bug(), bug(name="handle(2,0)")], pr=1, revision="head", target="a")
        self.publish([bug()])
        for pr in (1, 2):
            self.publish([], base="b", revision=f"quiet-{pr}", pr=pr, target="b")
        self.publish([], base="b", revision="c", fixed=FIXED)
        result = self.publish([], base="c", revision="next", pr=1, target="c", fixed=FIXED_TWO)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(records.prior(records.context(self.ci, "c", "next", 1, "c")), {"handle:zero": "handle(1,0)"})
        self.assertEqual(self.publish([], base="c", revision="other", pr=2, target="c")["verdict"], "PASS")

    def test_two_triggers_keep_independent_evidence(self):
        self.publish([bug()], pr=1, target="a")
        other = bug("PRE_EXISTING", "both")
        other["test"]["name"] = "handle(2,0)"
        self.publish([other], pr=1, target="a")
        self.assertEqual(records.prior(records.context(self.ci, "a", "c", 2, "a")), {})
        other["origin"] = "INTRODUCED"
        other["test"]["old"] = "pass"
        result = self.publish([other], pr=1, target="a")
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["bugs"][0]["test"]["name"], "handle(1,0)")
        self.assertEqual(self.publish([], pr=1, target="a")["verdict"], "FAIL")

    def test_fixing_a_different_baseline_trigger_cannot_clear_a_pr_trigger(self):
        self.publish([bug()], pr=1, target="a")
        other = bug("PRE_EXISTING", "both")
        other["test"]["name"] = "handle(2,0)"
        self.publish([other], pr=1, target="a")
        other_fix = {"handle:zero": {"name": "handle(2,0)", "new": "pass"}}
        result = self.publish([], revision="c", pr=1, target="a", fixed=other_fix)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(records.prior(records.context(self.ci, "a", "c", 1, "a")), {"handle:zero": "handle(1,0)"})

    def test_new_pr_head_can_fix_either_trigger_but_not_both(self):
        self.publish([bug(name="handle(2,0)")], base="z", revision="a")
        for pr, fixed, remaining in [(1, FIXED_TWO, "handle(1,0)"), (2, FIXED, "handle(2,0)")]:
            with self.subTest(pr=pr):
                first = self.publish([bug()], revision=f"head-{pr}", pr=pr, target="a")
                self.assertEqual(first["verdict"], "WARNING")
                revision = f"next-{pr}"
                result = self.publish([], revision=revision, pr=pr, target="a", fixed=fixed)
                self.assertEqual(result["verdict"], "WARNING")
                self.assertEqual([b["id"] for b in result["bugs"]], [first["bugs"][0]["id"]])
                self.assertNotIn("warnings", result)
                ci = records.context(self.ci, "a", revision, pr, "a")
                self.assertEqual(records.prior(ci), {"handle:zero": remaining})
                self.assertIn(remaining, records.hints(ci, "", self.root))

    def test_contradictions_do_not_erase_independent_failures(self):
        opts = {"pr": 1, "target": "a"}
        self.publish([bug()], **opts)
        self.publish([bug(name="handle(2,0)")], **opts)
        result = self.publish([], fixed=FIXED, **opts)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertIn("Conflicting", result["warnings"][0])
        self.assertEqual([b["test"]["name"] for b in result["bugs"]], ["handle(1,0)"])
        self.assertEqual(self.publish([], **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([], fixed=FIXED_TWO, **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([], **opts)["verdict"], "FAIL")

    def test_one_push_can_close_all_known_triggers(self):
        self.publish([bug()], pr=1, target="a")
        self.publish([bug(name="handle(2,0)")], pr=1, target="a")
        both = {"handle:zero": [FIXED["handle:zero"], FIXED_TWO["handle:zero"]]}
        result = self.publish([], revision="c", pr=1, target="a", fixed=both)
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(self.publish([], revision="c", pr=1, target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="c", revision="d")["verdict"], "PASS")

    def test_late_baseline_trigger_survives_a_different_closure(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c", fixed=FIXED)
        other = bug("PRE_EXISTING", "both", name="handle(2,0)")
        self.publish([other], base="c", revision="late", pr=1, target="c")
        records.record_merge(self.ci, 1, "c", "late")
        self.assertEqual(self.publish([], base="late", revision="d")["verdict"], "WARNING")
        self.assertEqual(records.prior(records.context(self.ci, "d", "e", None, None)), {"handle:zero": "handle(2,0)"})
        self.assertEqual(self.publish([], base="d", revision="e", fixed=FIXED_TWO)["verdict"], "PASS")

    def test_skipped_and_merged_triggers_remain_independent(self):
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="docs", revision="x", pr=1, target="docs")
        records.record_merge(self.ci, 1, "docs", "x")
        self.publish([bug(name="handle(2,0)")], base="x", revision="y", pr=2, target="x")
        records.record_merge(self.ci, 2, "x", "y")
        result = self.publish([], base="docs2", revision="z", fixed=FIXED)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertNotIn("warnings", result)
        self.assertEqual(self.publish([], base="z", revision="done", fixed=FIXED_TWO)["verdict"], "PASS")

    def test_incompatible_prototype_journal_cannot_silently_pass(self):
        self.ci.mkdir()
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            db.execute("CREATE TABLE snapshots (scope TEXT PRIMARY KEY, records TEXT)")
            records._store(db, "branch", {"handle:zero": {"title": "Crash", "trigger": "handle(1,0)"}})
        with self.assertRaisesRegex(ValueError, "incompatible"):
            self.publish([], base="docs", revision="head", pr=1, target="docs")

    def test_legacy_single_trigger_snapshots_can_still_be_closed(self):
        self.ci.mkdir()
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            records._init(db)
            records._store(db, "rev:a", {"handle:zero": {"title": "Crash", "trigger": "handle(1,0)"}})
        self.assertEqual(records.prior(records.context(self.ci, "a", "b", None, None)), {"handle:zero": "handle(1,0)"})
        self.assertEqual(self.publish([], fixed=FIXED)["verdict"], "PASS")

    def test_late_reproduction_supplies_the_trigger_for_an_inferred_warning(self):
        self.publish([bug("UNKNOWN", "unverified")], pr=1, target="a")
        self.publish([bug("PRE_EXISTING", "both")], base="z", revision="a")
        ci = records.context(self.ci, "a", "b", 1, "a")
        self.assertIn('["handle:zero", "handle(1,0)"]', records.hints(ci, "", self.root))
        self.assertEqual(self.publish([], revision="c", pr=1, target="a", fixed=FIXED)["verdict"], "PASS")

    def test_conflicting_second_trigger_does_not_replace_original_trigger(self):
        self.publish([bug()], base="z", revision="a")
        for finding in (bug(), bug("PRE_EXISTING", "both")):
            finding["test"]["name"] = "handle(2,0)"
            result = self.publish([finding], pr=1, target="a")
        self.assertEqual(result["verdict"], "WARNING")
        other_fix = {"handle:zero": {"name": "handle(2,0)", "new": "pass"}}
        result = self.publish([], revision="c", pr=1, target="a", fixed=other_fix)
        self.assertEqual(result["verdict"], "WARNING")

    def test_batch_ignores_unmerged_pr_against_skipped_revision(self):
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="docs", revision="x", pr=1, target="docs")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="c", revision="d")["verdict"], "PASS")

    def test_no_tlc_evidence_cannot_close_or_pass(self):
        self.publish([bug()])
        ci = records.context(self.ci, "b", "c", None, None)
        records.begin(self.root, ci)
        result = records.publish(self.root, ci, {"bugs": [], "fixed": FIXED}, review=True, tlc_incomplete=True)
        self.assertEqual(result["verdict"], "INCOMPLETE")
        self.assertEqual(len(result["bugs"]), 1)
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

    def test_inherited_pr_warning_survives_promotion_of_new_head(self):
        self.publish([bug()], pr=1, target="a")
        self.publish([], revision="c", pr=1, target="a")
        records.record_merge(self.ci, 1, "a", "c")
        self.assertEqual(self.publish([], revision="c")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="c", revision="d")["verdict"], "WARNING")

    def test_skipped_pr_tree_inherits_newer_branch_findings(self):
        self.publish([])
        self.publish([], base="b", revision="stack", pr=1, target="b")
        self.publish([bug()], base="b", revision="c")
        result = self.publish([], base="stack", revision="next", pr=2, target="stack")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="stack", revision="d")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="d", revision="e", fixed=FIXED)["verdict"], "PASS")

    def test_unmerged_evidence_on_a_skipped_pr_tree_stays_private(self):
        self.publish([], revision="stack", pr=1, target="a")
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="stack", revision="other", pr=2, target="stack")
        result = self.publish([], base="docs", revision="later", pr=3, target="docs")
        self.assertEqual(result["verdict"], "PASS")

    def test_interrupted_revert_keeps_both_branch_and_revert_evidence(self):
        self.publish([])
        self.publish([bug("UNKNOWN", "unverified", key="existing")], base="b", revision="c")
        self.publish([bug()], base="c", revision="b", pr=1, target="c")
        records.record_merge(self.ci, 1, "c", "b")
        records.begin(self.root, records.context(self.ci, "b", "new", None, None))
        for source in ("b", "docs"):
            result = self.publish([], base=source, revision=f"next-{source}", pr=2, target=source)
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual(len(result["bugs"]), 2)

    def test_branch_retry_does_not_blame_the_base_for_a_head_only_finding(self):
        for stage in ("completed", "incomplete", "interrupted"):
            with self.subTest(stage=stage):
                self.ci = self.root / stage
                self.publish([bug("INTRODUCED", "unverified")], incomplete=stage == "incomplete")
                if stage == "interrupted":
                    records.begin(self.root, records.context(self.ci, "a", "b", None, None))
                for _ in range(2):
                    result = self.publish([])
                    self.assertEqual(result["verdict"], "WARNING")
                    self.assertNotEqual(result["bugs"][0]["origin"], "PRE_EXISTING")
                self.assertEqual(self.publish([], revision="other", pr=1, target="a")["verdict"], "PASS")

    def test_branch_interruption_before_publication_keeps_known_pr_evidence(self):
        self.publish([])
        self.publish([bug(key="unrelated")], base="b", revision="unmerged", pr=2, target="b")
        first = self.publish([bug()], base="b", revision="merged", pr=1, target="b")
        records.record_merge(self.ci, 1, "b", "merged")
        records.begin(self.root, records.context(self.ci, "merged", "next", None, None))
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            self.assertEqual(records._load(db, "branch-tip"), "rev:merged")
        self.assertEqual(self.publish([], base="b", revision="other", pr=3, target="b")["verdict"], "PASS")
        for opts in (dict(base="docs", revision="next", pr=4, target="docs"), dict(base="merged", revision="batch")):
            result = self.publish([], **opts)
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual([b["id"] for b in result["bugs"]], [first["bugs"][0]["id"]])
        self.assertEqual(self.publish([], base="batch", revision="done", fixed=FIXED)["verdict"], "PASS")

    def test_incomplete_branch_carries_only_the_checked_pr_through_skips(self):
        self.publish([])
        self.publish([bug(key="unrelated")], base="b", revision="unmerged", pr=2, target="b")
        first = self.publish([bug()], base="b", revision="p", pr=1, target="b")
        self.publish([], base="b", revision="q", pr=1, target="b")
        records.record_merge(self.ci, 1, "b", "q")
        result = self.publish([], base="q", revision="later", fixed=FIXED, incomplete=True)
        self.assertEqual(result["verdict"], "INCOMPLETE")
        self.assertEqual(self.publish([], base="b", revision="other", pr=3, target="b")["verdict"], "PASS")
        for base in ("docs", "docs2"):
            result = self.publish([], base=base, revision="p-" + base, pr=4, target=base)
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual([b["id"] for b in result["bugs"]], [first["bugs"][0]["id"]])
        self.assertEqual(self.publish([], base="q", revision="batch")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="batch", revision="done", fixed=FIXED)["verdict"], "PASS")

    def test_incomplete_branch_does_not_import_unmerged_pr_failure(self):
        self.publish([bug()], pr=1, target="a")
        ci = records.context(self.ci, "a", "b", None, None)
        records.begin(self.root, ci)
        result = records.publish(self.root, ci, {"bugs": [], "fixed": FIXED}, review=True, tlc_incomplete=True)
        self.assertEqual(result["verdict"], "INCOMPLETE")
        self.assertEqual(self.publish([], base="docs", revision="next", pr=2, target="docs")["verdict"], "PASS")

    def test_incomplete_branch_revert_carries_warnings_without_moving_the_tip(self):
        self.publish([bug("UNKNOWN", "unverified")])
        self.assertEqual(self.publish([], revision="other", pr=1, target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="b", revision="a", incomplete=True)["verdict"], "INCOMPLETE")
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            self.assertEqual(records._load(db, "branch-tip"), "rev:b")
        self.assertEqual(self.publish([], revision="next", pr=2, target="a")["verdict"], "WARNING")
        self.assertEqual(self.publish([], revision="d")["verdict"], "WARNING")

    def test_completed_identical_branch_carries_observations_without_a_self_parent(self):
        self.publish([])
        self.publish([bug("UNKNOWN", "unverified", "private")], base="docs", revision="docs", pr=1, target="docs")
        first = self.publish([bug("UNKNOWN", "unverified")], base="docs", revision="docs")
        self.assertEqual(first["verdict"], "WARNING")
        result = self.publish([], base="docs2", revision="x", pr=2, target="docs2")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual([b["id"] for b in result["bugs"]], [first["bugs"][0]["id"]])
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            self.assertEqual(records._load(db, "branch-tip"), "rev:docs")
            self.assertEqual(list(records._load(db, "rev:docs")), ["handle:zero"])

    def test_revert_reopens_the_affected_trigger_but_keeps_later_evidence(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c", fixed=FIXED)
        self.publish([bug(name="handle(2,0)")], base="c", revision="d")
        self.assertEqual(self.publish([], base="d", revision="b")["verdict"], "WARNING")
        result = self.publish([], base="b", revision="e", fixed=FIXED)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertNotIn("warnings", result)
        self.assertEqual(self.publish([], base="e", revision="f", fixed=FIXED_TWO)["verdict"], "PASS")

    def test_return_to_an_earlier_tree_does_not_lose_history(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([])
        self.publish([], base="b", revision="c")
        self.publish([], base="c", revision="b")
        self.assertEqual(self.publish([], base="b", revision="next")["verdict"], "WARNING")

    def test_reusing_an_affected_tree_retains_its_old_inherited_warning(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c")
        self.publish([], base="c", revision="b")
        self.assertEqual(self.publish([], base="b", revision="d", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="d", revision="c")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="c", revision="e")["verdict"], "WARNING")

    def test_revert_keeps_discoveries_made_after_the_original_tree(self):
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="b", revision="c")
        self.assertEqual(self.publish([], base="c", revision="a")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="a", revision="next")["verdict"], "WARNING")

    def test_revert_to_affected_tree_warns_immediately(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c")
        self.assertEqual(self.publish([], base="c", revision="d", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="d", revision="c")["verdict"], "WARNING")

    def test_fenced_report_accepts_only_one_json_object(self):
        self.assertEqual(records.parse('```json\n{"bugs":[]}\n```'), {"bugs": []})
        with self.assertRaises(ValueError):
            records.parse('```json\n{"bugs":[]}\n```\nOther text')
        with self.assertRaises(ValueError):
            records.parse('```\n{"bugs":[], "bugs":[]}\n```')

    def test_invalid_fixes_do_not_suppress_a_regression_or_corrupt_history(self):
        self.publish([bug()])
        fixed = {"handle:zero": "pass", "ghost": {"name": "oops", "new": "pass"}}
        result = self.publish([bug(key="second")], base="b", revision="c", fixed=fixed)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(len(result["bugs"]), 2)
        self.assertEqual(len(result["warnings"]), 2)
        self.assertEqual(self.publish([], base="b", revision="c", fixed=FIXED)["verdict"], "FAIL")
        self.assertEqual(len(self.publish([], base="b", revision="c")["bugs"]), 1)

    def test_prior_hints_are_bounded_but_history_is_not(self):
        bugs = [bug("UNKNOWN", "unverified", f"service.method{i}:x") for i in range(100)]
        self.publish(bugs)
        ci = records.context(self.ci, "b", "c", None, None)
        hints = records.hints(ci, "method99 triggers this", self.root)
        self.assertIn("service.method99:x", hints)
        self.assertLess(len(hints), 370)
        self.assertIn("prior.json", hints)
        self.assertEqual(len(json.loads((self.root / "prior.json").read_text())), 100)
        self.assertEqual(len(self.publish([], base="b", revision="c")["bugs"]), 100)

    def test_long_reproduction_can_still_be_matched(self):
        original = bug()
        original["test"]["name"] = "test --input " + "a" * 250
        self.publish([original])
        ci = records.context(self.ci, "b", "c", None, None)
        self.assertIn("prior.json", records.hints(ci, "", self.root))
        name = json.loads((self.root / "prior.json").read_text())["handle:zero"]
        fixed = {"handle:zero": {"name": name, "new": "pass"}}
        self.assertEqual(self.publish([], base="b", revision="c", fixed=fixed)["verdict"], "PASS")

    def test_fix_must_use_the_known_trigger_even_after_a_quiet_run(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c")
        for trigger in ("handle(1,1)", "handle(1, 0)"):
            result = self.publish([], base="c", revision="d", fixed={"handle:zero": {"name": trigger, "new": "pass"}})
            self.assertEqual(result["verdict"], "WARNING")
            self.assertIn("trigger", result["warnings"][0])
        self.assertEqual(self.publish([], base="c", revision="d")["verdict"], "WARNING")

    def test_fix_only_closes_the_affected_revision(self):
        self.publish([bug("PRE_EXISTING", "both")], base="z", revision="a")
        for kwargs in ({"pr": 3, "target": "a"}, {}):
            self.assertEqual(self.publish([], fixed=FIXED, **kwargs)["verdict"], "PASS")
            self.assertEqual(self.publish([], **kwargs)["verdict"], "PASS")
            self.assertEqual(self.publish([], revision="next", **kwargs)["verdict"], "WARNING")

    def test_repeat_observation_keeps_both_triggers_until_each_is_resolved(self):
        self.publish([bug()])
        other = bug("PRE_EXISTING", "both")
        other["test"]["name"] = "handle(2,0)"
        self.publish([other], base="b", revision="c")
        ci = records.context(self.ci, "c", "d", None, None)
        self.assertEqual(records.prior(ci), {"handle:zero": ["handle(1,0)", "handle(2,0)"]})
        hints = records.hints(ci, "", self.root)
        self.assertIn("handle(1,0)", hints)
        self.assertIn("handle(2,0)", hints)
        self.assertEqual(self.publish([], base="c", revision="d", fixed=FIXED)["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="d", revision="e", fixed=FIXED_TWO)["verdict"], "PASS")

    def test_explain_names_a_problem_that_text_around_the_json_hides(self):
        text = "Expected only JSON, without other text"
        repeated = "Repeated bug keys require distinct test inputs"
        twice = json.dumps({"bugs": [bug(proof="unverified"), bug(proof="unverified")]})
        for report, expected in (
            ('Final report:\n\n{"bugs":[]}', text),
            ('{"bugs":[]}\nDone.', text),
            ('Report:\n```json\n{"bugs":[]}\n```\n', text),
            (f"Final report:\n\n{twice}", f"{text}. {repeated}"),
            ('Report: {"bugs":[], "bugs":[]}', f"{text}. Repeated key in CI bug report"),
            (twice, repeated),
            ('{"bugs":[}', "Expecting value: line 1 column 10 (char 9)"),
            ('Report: {"bugs":[}', "Expecting value: line 1 column 1 (char 0)"),
            ("} NO BUGS {", "Expecting value: line 1 column 1 (char 0)"),
            ('{"bugs":[]}\n{"bugs":[]}', "Extra data: line 2 column 1 (char 12)"),
        ):
            with self.subTest(report=report):
                with self.assertRaises(ValueError) as stop:
                    records.parse(report)
                self.assertEqual(records.explain(report, stop.exception), expected)

    def test_first_report_blocks_even_when_revisions_are_identical(self):
        self.assertEqual(self.publish([bug("PRE_EXISTING", "both")], revision="a")["verdict"], "FAIL")

    def test_reverting_an_unmerged_pr_to_its_base_does_not_taint_main(self):
        self.publish([bug()], pr=5, target="a")
        self.publish([], revision="a", pr=5, target="a")
        self.assertEqual(self.publish([], revision="other", pr=6, target="a")["verdict"], "PASS")

    def test_empty_push_preserves_unresolved_evidence_only_for_the_same_pr(self):
        self.publish([bug()], pr=5, target="a")
        self.publish([], revision="a", pr=5, target="a")
        self.assertEqual(self.publish([], revision="other", pr=6, target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([], revision="next", pr=5, target="a")["verdict"], "FAIL")
        self.assertEqual(self.publish([], revision="final", pr=5, target="a", fixed=FIXED)["verdict"], "PASS")

    def test_empty_pr_cannot_add_an_inferred_bug_to_main(self):
        result = self.publish([bug("UNKNOWN", "unverified")], revision="a", pr=5, target="a")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], revision="other", pr=6, target="a")["verdict"], "PASS")

    def test_identical_pr_cannot_publish_another_trigger_to_main(self):
        self.publish([bug()])
        other = bug("PRE_EXISTING", "both", name="handle(2,0)")
        result = self.publish([other], base="b", revision="b", pr=1, target="b")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="b", revision="d", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="d", revision="e")["verdict"], "PASS")

    def test_late_pr_cannot_reparent_an_already_checked_branch_tree(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c")
        self.publish([], revision="c", pr=5, target="a")
        self.assertEqual(self.publish([], base="c", revision="d", pr=6, target="c")["verdict"], "WARNING")

    def test_pr_revert_observations_are_private_until_checked_on_branch(self):
        self.publish([])
        self.publish([bug("UNKNOWN", "unverified")], base="b", revision="a", pr=1, target="b")
        self.assertEqual(self.publish([], base="b", revision="c", pr=2, target="b")["verdict"], "PASS")
        records.record_merge(self.ci, 1, "b", "a")
        self.assertEqual(self.publish([], base="a", revision="d", pr=3, target="a")["verdict"], "WARNING")

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "install the project dependencies for schema checks")
    def test_results_match_the_consumer_schema(self):
        from jsonschema import Draft202012Validator

        schema = json.loads(Path(__file__).with_name("ci-bugs.schema.json").read_text())
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        records.begin(self.root, records.context(self.ci, "a", "b", None, None))
        results = [
            json.loads((self.root / "ci-bugs.json").read_text()),
            self.publish([]),
            self.publish([bug("UNKNOWN", "unverified")], pr=1, target="a"),
            self.publish([bug()], pr=2, target="a"),
        ]
        self.assertEqual([r["verdict"] for r in results], ["INCOMPLETE", "PASS", "WARNING", "FAIL"])
        for result in results:
            validator.validate(result)
        for example in schema["examples"]:
            validator.validate(example)

    def test_incomplete_context_is_rejected(self):
        for args in [
            (None, "a", "b", None, None),
            (self.ci, "a", "b", 1, None),
            (self.ci, "a", "b", None, "a"),
            (self.ci, "a", "b", 0, "a"),
        ]:
            with self.assertRaises(ValueError):
                records.context(*args)

    def test_late_base_finding_does_not_invalidate_branch_publication(self):
        branch = records.context(self.ci, "a", "b", None, None)
        records.begin(self.root, branch)
        self.publish([bug("PRE_EXISTING", "both")], base="b", revision="p", pr=1, target="b")
        result = records.publish(self.root, branch, {"bugs": []}, review=False)
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "PASS")

    def test_superseded_attempt_cannot_publish_a_second_verdict(self):
        ci = records.context(self.ci, "a", "b", None, None)
        records.begin(self.root, ci)
        old = ci.copy()
        records.begin(self.root, ci)
        with self.assertRaises(ValueError):
            records.publish(self.root, old, {"bugs": []}, review=False)
        records.publish(self.root, ci, {"bugs": [bug()]}, review=False)
        with self.assertRaises(ValueError):
            records.publish(self.root, ci, {"bugs": []}, review=False)
        self.assertEqual(json.loads((self.root / "ci-bugs.json").read_text())["verdict"], "FAIL")

    def test_partial_publication_rolls_back_history(self):
        ci = records.context(self.ci, "a", "b", None, None)
        records.begin(self.root, ci)
        with patch.object(records, "_stage", side_effect=OSError), self.assertRaises(OSError):
            records.publish(self.root, ci, {"bugs": [bug()]}, review=False)
        self.assertEqual(records.prior(ci), {})
        self.assertEqual(self.publish([])["verdict"], "PASS")

    def test_cannot_silently_clear_a_failure_for_identical_code(self):
        self.publish([bug()], pr=1, target="a")
        self.assertEqual(self.publish([], pr=1, target="a", fixed=FIXED)["verdict"], "FAIL")
        self.assertEqual(self.publish([], pr=1, target="a")["verdict"], "FAIL")
        self.assertEqual(self.publish([], revision="c", pr=1, target="a", fixed=FIXED)["verdict"], "PASS")

    def test_shared_base_does_not_mix_evidence_across_prs(self):
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a")
        result = self.publish([bug()], pr=2, revision="c", target="a")
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["bugs"][0]["origin"], "INTRODUCED")
        self.assertEqual(self.publish([bug()], base="b", revision="d")["verdict"], "FAIL")

    def test_same_code_cannot_fix_a_reproduced_baseline_bug(self):
        self.publish([bug("PRE_EXISTING", "both")])
        self.assertEqual(self.publish([], fixed=FIXED)["verdict"], "FAIL")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

    def test_failed_commit_does_not_publish_a_verdict(self):
        ci = records.context(self.ci, "a", "b", None, None)
        self.publish([])
        records.begin(self.root, ci)
        reader, writer = records._connect(ci), records._connect(ci)
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM checks").fetchall()
        writer.execute("PRAGMA busy_timeout=0")
        with patch.object(records, "_connect", return_value=writer), self.assertRaises(sqlite3.OperationalError):
            records.publish(self.root, ci, {"bugs": [bug()]}, review=False)
        reader.rollback()
        self.assertEqual(json.loads((self.root / "ci-bugs.json").read_text())["verdict"], "INCOMPLETE")
        self.assertEqual((self.root / "bugs.md").read_text(), "INCOMPLETE\n")
        self.assertEqual(records.prior(ci), {})

    def test_contradictory_origin_does_not_discard_or_mislabel_a_reproduction(self):
        for pr, origin in enumerate(("INTRODUCED", "NEWLY_EXPOSED"), 1):
            result = self.publish([bug(origin, "both")], pr=pr, target="a")
            self.assertEqual(result["verdict"], "FAIL")
            self.assertEqual(result["bugs"][0]["origin"], "UNKNOWN")

    def test_origin_is_not_the_result_of_one_test_input(self):
        for origin in records.ORIGINS:
            for old in ("pass", "absent", "reproduced", "unknown"):
                with self.subTest(origin=origin, old=old):
                    finding = bug(origin)
                    finding["test"]["old"] = old
                    report = {"bugs": [finding]}
                    self.assertEqual(records.parse(json.dumps(report)), report)

    def test_invalid_or_unsubstantiated_result(self):
        for value in [
            {},
            {"bugs": [bug(), bug()]},
            {"bugs": [bug(), bug("UNKNOWN", "unverified")]},
            {"bugs": [bug("UNKNOWN", "unverified"), bug()]},
            {"bugs": [bug()], "fixed": {"handle:zero": [FIXED_TWO["handle:zero"], FIXED["handle:zero"]]}},
            {"bugs": [bug("INVALID")]},
            {"bugs": [dict(bug(), test={"name": "test", "old": [], "new": "reproduced"})]},
            {"bugs": [dict(bug(), test="build failed")]},
            {"bugs": [dict(bug(), test={"name": "test", "old": "timeout", "new": "reproduced"})]},
            {"bugs": [dict(bug(), test={"name": "test", "old": "pass", "new": "error"})]},
            {"bugs": [bug()], "fixed": FIXED},
            {"bugs": [dict(bug(), effect="fail")]},
            {"bugs": [dict(bug(), reported_before=True)]},
            {"bugs": [dict(bug(), match="known")]},
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                records.parse(json.dumps(value))
