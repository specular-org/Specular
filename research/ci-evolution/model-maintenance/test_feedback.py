"""Developer decisions use the saved check, never another agent turn."""

import json
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import bug_records as records
from test_bug_records import FIXED, FIXED_TWO, bug


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "ci"
        self.count = 0

    def check(self, *bugs, base="a", revision="b", pr=None, target=None, fixed=None, **flags):
        self.count += 1
        run = self.root / f"run-{self.count}"
        run.mkdir()
        ci = records.context(self.directory, base, revision, pr, target)
        records.begin(run, ci)
        result = records.publish(run, ci, {"bugs": list(bugs), "fixed": fixed or {}}, review=False, **flags)
        return run, ci, result

    def ignore(self, check, index=0):
        run, ci, result = check
        return records.ignore(run, ci, result["bugs"][index]["id"], "alice", "Expected behavior")

    def checks(self):
        with sqlite3.connect(self.directory / "bugs.sqlite3") as db:
            return [
                (json.loads(r), json.loads(p))
                for r, p in db.execute("SELECT result, report FROM checks ORDER BY rowid")
            ]

    def test_decision_preserves_original_and_only_removes_selected_id(self):
        original = self.check(bug(), bug("UNKNOWN", "unverified", key="retry"), pr=1, target="a")
        result = self.ignore(original)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(result["bugs"], original[2]["bugs"][1:])
        before, after = self.checks()
        self.assertEqual(before[0], original[2])
        self.assertEqual(after[0], result)
        (entry,) = after[1]["ignored"]
        self.assertEqual(entry["id"], original[2]["bugs"][0]["id"])
        self.assertEqual((entry["actor"], entry["reason"]), ("alice", "Expected behavior"))
        self.assertIsNotNone(datetime.fromisoformat(entry["time"]).tzinfo)
        self.assertEqual(after[0]["revision"], "b")
        self.assertEqual(self.ignore(original, 1)["verdict"], "PASS")

    def test_dismissal_covers_all_reviewed_inputs_but_not_a_new_reproduction(self):
        check = self.check(bug(), bug(name="handle(2,0)"), pr=1, target="a")
        self.assertEqual(self.ignore(check)["verdict"], "PASS")
        self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "PASS")
        self.assertEqual(self.check(pr=1, target="a", revision="c")[2]["verdict"], "PASS")
        self.assertEqual(self.check(bug(name="handle(3,0)"), pr=1, target="a")[2]["verdict"], "WARNING")

    def test_later_push_recognizes_the_reviewed_bug_without_hiding_it(self):
        original = self.check(bug(), pr=1, target="a")
        self.assertEqual(self.ignore(original)["verdict"], "PASS")
        self.assertEqual(self.check(pr=1, target="a", revision="quiet")[2]["verdict"], "PASS")
        for revision, name in (("c", "handle(1,0)"), ("d", "handle(2,0)")):
            with self.subTest(revision=revision):
                result = self.check(bug(name=name), pr=1, target="a", revision=revision)[2]
                self.assertEqual(result["verdict"], "WARNING")
                (finding,) = result["bugs"]
                self.assertEqual(finding["id"], original[2]["bugs"][0]["id"])
                self.assertTrue(finding["reported_before"])
                self.assertEqual(finding["effect"], "warning")
                self.assertEqual(finding["test"]["name"], name)

    def test_reviewed_key_is_a_matching_hint_only_on_its_own_pr(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        for pr in (1, 2):
            ci = records.context(self.directory, "a", "next", pr, "a")
            run = self.root / f"next-{pr}"
            run.mkdir()
            records.begin(run, ci)
            hints = records.hints(ci, "handle", run)
            if pr == 1:
                self.assertIn('["handle:zero", "handle(1,0)"]', hints)
                self.assertNotIn("Expected behavior", hints)
            else:
                self.assertEqual(hints, "")
            self.assertEqual(records.publish(run, ci, {"bugs": []}, review=False)["verdict"], "PASS")

    def test_a_changed_risk_or_uncertain_match_still_blocks_later_pushes(self):
        for pr, match in enumerate(("easier", "uncertain"), 1):
            self.ignore(self.check(bug(), pr=pr, target="a"))
            result = self.check(dict(bug(name="handle(2,0)"), match=match), pr=pr, target="a", revision="c")[2]
            self.assertEqual(result["verdict"], "FAIL")
            self.assertFalse(result["bugs"][0]["reported_before"])
            self.assertEqual(self.check(bug(), pr=pr, target="a", revision="d")[2]["verdict"], "FAIL")

    def test_a_different_bug_still_blocks_the_pr(self):
        original = self.check(bug(), pr=1, target="a")
        self.ignore(original)
        result = self.check(bug(), bug(key="retry:overflow"), pr=1, target="a", revision="c")[2]
        self.assertEqual(result["verdict"], "FAIL")
        blocking, reviewed = result["bugs"]
        self.assertEqual(blocking["effect"], "fail")
        self.assertEqual(reviewed["id"], original[2]["bugs"][0]["id"])
        self.assertEqual(reviewed["effect"], "warning")

    def test_ignored_bug_returns_after_a_verified_fix_on_this_pr(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        self.assertEqual(self.check(pr=1, target="a", revision="c", fixed=FIXED)[2]["verdict"], "PASS")
        result = self.check(bug(name="handle(2,0)"), pr=1, target="a", revision="d")[2]
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(result["bugs"][0]["reported_before"])

    def test_branch_fix_supersedes_a_review_on_an_older_pr_push(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        self.check(bug(), base="a", revision="main")
        self.check(base="main", revision="fixed", fixed=FIXED)
        result = self.check(bug(name="handle(2,0)"), pr=1, base="fixed", target="fixed", revision="next")[2]
        self.assertEqual(result["verdict"], "FAIL")
        self.assertFalse(result["bugs"][0]["reported_before"])

    def test_dismissing_an_inherited_bug_does_not_change_the_base(self):
        self.check(bug(), base="z", revision="a")
        check = self.check(pr=1, target="a")
        self.assertEqual(self.ignore(check)["verdict"], "PASS")
        self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "PASS")
        self.assertEqual(self.check(pr=2, target="a")[2]["verdict"], "WARNING")
        # The decision stays with PR 1 on its later pushes.
        self.assertEqual(self.check(pr=1, target="a", revision="c")[2]["verdict"], "PASS")
        self.assertEqual(self.check(base="a", revision="d")[2]["verdict"], "WARNING")

    def test_pr_keeps_a_dismissed_input_after_a_push_and_a_new_target(self):
        self.check(base="z", revision="a")
        self.assertEqual(self.ignore(self.check(bug(), pr=1, target="a"))["verdict"], "PASS")
        # The branch moves to c; the PR is checked again on it with a new head.
        self.check(base="a", revision="c")
        result = self.check(pr=1, base="c", target="c", revision="d")[2]
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["bugs"], [])
        # As on the same code, reporting the input again shows it as a known bug.
        result = self.check(bug(), pr=1, base="c", target="c", revision="d")[2]
        self.assertEqual((result["verdict"], result["bugs"][0]["reported_before"]), ("WARNING", True))
        # Another input of the same bug was not reviewed.
        result = self.check(bug(name="handle(2,0)"), pr=1, base="c", target="c", revision="e")[2]
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(result["bugs"][0]["test"]["name"], "handle(2,0)")

    def test_merge_on_a_target_ahead_of_the_model_keeps_the_dismissal(self):
        # The model is at a; the target moved to b without a check.
        self.check(base="z", revision="a")
        self.assertEqual(self.ignore(self.check(bug(), pr=1, base="a", target="b", revision="c"))["verdict"], "PASS")
        self.assertTrue(records.record_merge(self.directory, 1, "a", "c"))
        _, ci, result = self.check(base="c", revision="d")
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(records.prior(ci), {})

    def test_ignoring_a_reproduction_also_hides_the_inference_it_superseded(self):
        self.check(bug("UNKNOWN", "unverified"), base="z", revision="a")
        original = self.check(bug(), pr=1, target="a")
        self.assertEqual(self.ignore(original)["verdict"], "PASS")
        self.assertEqual(records.prior(original[1]), {})
        self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "PASS")
        self.assertEqual(self.check(pr=2, target="a")[2]["verdict"], "WARNING")
        records.record_merge(self.directory, 1, "a", "b")
        self.assertEqual(self.check(base="b", revision="c")[2]["verdict"], "PASS")

    def test_rechecking_a_dismissed_known_key_keeps_its_branch_history(self):
        self.check(bug(), base="z", revision="a")
        for pr, match in enumerate((None, None, "easier", "uncertain"), start=1):
            with self.subTest(pr=pr, match=match):
                self.ignore(self.check(pr=pr, target="a"))
                origin = "UNKNOWN" if match == "uncertain" else "PRE_EXISTING"
                evidence = bug(origin, "both", name=f"handle({pr},0)")
                if match:
                    evidence["match"] = match
                _, _, result = self.check(evidence, pr=pr, target="a")
                self.assertEqual(result["verdict"], "FAIL" if match else "WARNING")
                self.assertEqual(result["bugs"][0]["reported_before"], not match)

    def test_exact_merge_applies_the_decision_only_to_the_merged_tree(self):
        self.check(bug(), base="z", revision="a")
        check = self.check(base="docs", pr=1, target="docs")
        self.ignore(check)
        records.record_merge(self.directory, 1, "docs", "b")
        self.assertEqual(self.check(base="b", revision="c", pr=2, target="b")[2]["verdict"], "PASS")
        self.assertEqual(self.check(base="docs", revision="c", pr=3, target="docs")[2]["verdict"], "WARNING")
        with self.assertRaises(ValueError):
            self.ignore(check)

    def test_changed_merge_cannot_close_an_inherited_bug(self):
        self.check(bug(), base="z", revision="a")
        self.ignore(self.check(pr=1, target="a"))
        self.check(bug(name="handle(2,0)"), revision="c")
        records.record_merge(self.directory, 1, "c", "merged", pr_revision="b")
        after = self.check(base="c", revision="merged")
        self.assertEqual(after[2]["verdict"], "WARNING")
        self.assertCountEqual(records.prior(after[1])["handle:zero"], ["handle(1,0)", "handle(2,0)"])

    def test_merged_dismissal_does_not_close_another_prs_unreviewed_input(self):
        self.check(bug(), base="z", revision="a")
        first = self.check(pr=1, target="a")
        self.check(bug(name="handle(2,0)"), pr=2, target="a", revision="c")
        self.ignore(first)
        records.record_merge(self.directory, 1, "a", "b")
        records.record_merge(self.directory, 2, "b", "merged", pr_revision="c")
        _, ci, result = self.check(base="b", revision="merged")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(records.prior(ci), {"handle:zero": "handle(2,0)"})

    def test_changed_merge_carries_pr_reports_without_the_dismissal(self):
        for base, landed in (("a", "merged"), ("newer", "b")):
            for recheck in (False, True):
                with self.subTest(base=base, landed=landed, recheck=recheck):
                    self.directory = self.root / f"ci-{base}-{recheck}"
                    self.ignore(self.check(bug(), bug(name="handle(2,0)"), pr=1, target="a"))
                    if recheck:
                        self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "PASS")
                    if base != "a":
                        self.check(revision=base)
                    records.record_merge(self.directory, 1, base, landed, pr_revision="b")
                    _, ci, result = self.check(base=base, revision=landed)
                    self.assertEqual(result["verdict"], "WARNING")
                    self.assertTrue(result["bugs"][0]["reported_before"])
                    self.assertCountEqual(records.prior(ci)["handle:zero"], ["handle(1,0)", "handle(2,0)"])

    def test_exact_merge_keeps_a_pr_only_dismissal_after_a_quiet_recheck(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "PASS")
        records.record_merge(self.directory, 1, "a", "b")
        _, ci, result = self.check(base="b", revision="next")
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(records.prior(ci), {})

    def test_changed_merge_keeps_each_reviewed_input_until_that_input_is_fixed(self):
        for dismiss_second in (False, True):
            with self.subTest(dismiss_second=dismiss_second):
                self.directory = self.root / f"ci-{dismiss_second}"
                self.ignore(self.check(bug(), pr=1, target="a"))
                second = self.check(bug(name="handle(2,0)"), pr=1, target="a")
                if dismiss_second:
                    self.ignore(second)
                records.record_merge(self.directory, 1, "a", "merged", pr_revision="b")
                _, ci, result = self.check(revision="merged", fixed=FIXED_TWO)
                self.assertEqual(result["verdict"], "WARNING")
                self.assertEqual(records.prior(ci), {"handle:zero": "handle(1,0)"})

    def test_merged_verified_fix_cancels_prior_dismissal(self):
        self.ignore(self.check(bug(), base="z", revision="a"))
        self.assertEqual(self.check(bug(), pr=1, target="a", revision="c")[2]["verdict"], "WARNING")
        self.assertEqual(self.check(pr=1, target="a", revision="d", fixed=FIXED)[2]["verdict"], "PASS")
        records.record_merge(self.directory, 1, "a", "d")
        self.assertEqual(self.check(bug(), base="d", revision="e")[2]["verdict"], "FAIL")

    def test_dismissed_observation_from_before_a_branch_fix_does_not_cancel_the_fix(self):
        self.check(bug(), base="z", revision="a")
        self.check(bug(), pr=1, target="a", revision="head")
        self.check(revision="good", fixed=FIXED)
        self.ignore(self.check(pr=1, base="good", target="good", revision="quiet"))
        records.record_merge(self.directory, 1, "good", "quiet")
        self.assertEqual(self.check(bug(), base="quiet", revision="new")[2]["verdict"], "FAIL")

    def test_superseded_report_is_not_a_fix_for_another_pr(self):
        self.ignore(self.check(bug(), pr=1, target="a", revision="head"))
        self.check(bug())
        self.check(base="b", revision="c", fixed=FIXED)
        self.ignore(self.check(bug(), base="c", revision="d"))
        self.check(pr=1, base="d", target="d", revision="quiet")
        self.check(bug(name="handle(2,0)"), pr=2, base="d", target="d", revision="p")
        records.record_merge(self.directory, 1, "d", "quiet")
        records.record_merge(self.directory, 2, "quiet", "merged", pr_revision="p")
        self.assertEqual(self.check(base="quiet", revision="merged")[2]["verdict"], "WARNING")

    def test_retargeting_a_dismissed_but_reproduced_tree_after_a_fix_fails(self):
        self.check(bug(), base="z", revision="a")
        self.ignore(self.check(bug(), pr=1, target="a", revision="head"))
        self.check(pr=1, target="a", revision="head")
        self.check(revision="good", fixed=FIXED)
        self.assertEqual(self.check(pr=1, base="good", target="good", revision="head")[2]["verdict"], "FAIL")

    def test_exact_merge_does_not_revive_a_dismissed_input_when_another_appears(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        self.check(bug(name="handle(2,0)"), pr=1, target="a")
        records.record_merge(self.directory, 1, "a", "b")
        self.assertEqual(self.check(base="b", revision="c", fixed=FIXED_TWO)[2]["verdict"], "PASS")

    def test_ignoring_a_pr_recurrence_does_not_erase_the_verified_fix(self):
        for name in ("handle(1,0)", "handle(2,0)"):
            with self.subTest(name=name):
                self.directory = self.root / name
                self.check(bug(), base="z", revision="a")
                self.check(pr=1, target="a", revision="fixed", fixed=FIXED)
                self.ignore(self.check(bug(name=name), pr=1, target="a", revision="again"))
                self.assertEqual(self.check(bug(), pr=1, target="a", revision="new")[2]["verdict"], "FAIL")

    def test_later_evidence_on_the_same_code_is_not_automatically_ignored(self):
        original = self.check(bug(), pr=1, target="a")
        self.ignore(original)
        again = self.check(bug(name="handle(2,0)"), pr=1, target="a")
        self.assertEqual(again[2]["verdict"], "WARNING")
        self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "WARNING")

    def test_inference_after_dismissal_survives_a_quiet_recheck_or_exact_merge(self):
        for inherited in (False, True):
            with self.subTest(inherited=inherited):
                self.directory = self.root / f"ci-{inherited}"
                if inherited:
                    self.check(bug(), base="z", revision="a")
                self.ignore(self.check(*(() if inherited else (bug(),)), pr=1, target="a"))
                _, ci, result = self.check(bug("UNKNOWN", "unverified"), pr=1, target="a")
                self.assertEqual(result["verdict"], "WARNING")
                self.assertEqual(records.prior(ci), {"handle:zero": None})
                self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "WARNING")
                records.record_merge(self.directory, 1, "a", "b")
                self.assertEqual(self.check(base="b", revision="c")[2]["verdict"], "WARNING")

    def test_fix_for_a_reviewed_input_keeps_a_later_inference_open(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        self.check(bug("UNKNOWN", "unverified"), pr=1, target="a", revision="c")
        _, ci, result = self.check(pr=1, target="a", revision="d", fixed=FIXED)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(records.prior(ci), {"handle:zero": None})
        self.assertEqual(self.check(pr=1, target="a", revision="d")[2]["verdict"], "WARNING")
        records.record_merge(self.directory, 1, "a", "d")
        self.assertEqual(self.check(base="d", revision="e")[2]["verdict"], "WARNING")

    def test_after_dismissal_a_revert_cannot_hide_another_failure(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        self.check(dict(bug(), match="easier"), pr=1, target="a", revision="c")
        self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "FAIL")

    def test_return_to_a_reported_branch_revision_is_not_a_recurrence_after_ignore(self):
        self.check(bug())
        self.ignore(self.check(base="b", revision="c"))
        _, _, result = self.check(bug(), base="c", revision="b")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertTrue(result["bugs"][0]["reported_before"])

    def test_ignored_report_on_earlier_pr_push_counts_only_after_merge(self):
        for landed in ("c", "merged"):
            with self.subTest(landed=landed):
                self.directory = self.root / f"ci-{landed}"
                self.ignore(self.check(bug(), pr=1, target="a"))
                self.assertEqual(self.check(pr=1, target="a", revision="c")[2]["verdict"], "PASS")
                self.assertEqual(self.check(bug(), pr=2, target="a")[2]["verdict"], "FAIL")
                records.record_merge(self.directory, 1, "a", landed, pr_revision="c")
                _, _, result = self.check(bug(), base=landed, revision="next")
                self.assertEqual(result["verdict"], "WARNING")
                self.assertTrue(result["bugs"][0]["reported_before"])

    def test_cannot_clear_other_warnings_or_incomplete_work(self):
        for flags, expected in [
            ({"failed_checks": ["optional"]}, "WARNING"),
            ({"tlc_incomplete": True}, "INCOMPLETE"),
            ({"incomplete": True}, "INCOMPLETE"),
        ]:
            with self.subTest(flags=flags):
                check = self.check(bug(), **flags)
                self.assertEqual(self.ignore(check)["verdict"], expected)

    def test_pr_feedback_does_not_suppress_another_pr_with_the_same_tree(self):
        original = self.check(bug(), pr=1, target="a")
        other = self.check(bug(), pr=2, target="a")
        self.assertEqual(other[2]["verdict"], "FAIL")
        self.assertEqual(self.ignore(original)["verdict"], "PASS")
        self.assertEqual(self.check(pr=2, target="a")[2]["verdict"], "FAIL")
        self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "PASS")

    def test_branch_feedback_on_identical_code_keeps_new_evidence(self):
        check = self.check(bug("UNKNOWN", "unverified"), revision="a")
        self.assertEqual(self.ignore(check)["verdict"], "PASS")
        self.assertEqual(self.check(base="docs", revision="next")[2]["verdict"], "PASS")
        later = self.check(bug(), base="next", revision="next2")[2]
        self.assertEqual(later["verdict"], "WARNING")
        self.assertTrue(later["bugs"][0]["reported_before"])

    def test_dismissal_does_not_make_a_merged_report_new_or_hide_a_worse_trigger(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        records.record_merge(self.directory, 1, "a", "b")
        for pr, match, expected in ((2, {}, "WARNING"), (3, {"match": "easier"}, "FAIL")):
            check = self.check(dict(bug(), **match), base="b", revision="c", pr=pr, target="b")
            self.assertEqual(check[2]["verdict"], expected)
        self.check(bug(), base="b", revision="c")
        self.assertEqual(self.check(base="c", revision="d", fixed=FIXED)[2]["verdict"], "PASS")
        self.assertEqual(self.check(bug(), base="d", revision="e")[2]["verdict"], "FAIL")

    def test_ignoring_an_inherited_warning_does_not_erase_a_verified_pr_fix(self):
        self.check(bug(), base="z", revision="a")
        self.assertEqual(self.check(pr=1, target="a", fixed=FIXED)[2]["verdict"], "PASS")
        self.ignore(self.check(pr=1, target="a", revision="c"))
        recurrence = self.check(bug(name="handle(2,0)"), pr=1, target="a", revision="d")
        self.assertEqual(recurrence[2]["verdict"], "FAIL")

    def test_incomplete_batch_keeps_prior_reports_on_both_sides_of_a_skipped_base(self):
        self.ignore(self.check(bug(), base="z", revision="a"))
        self.check(base="docs", revision="b", incomplete=True)
        for pr, base in enumerate(("docs", "b"), start=1):
            with self.subTest(base=base):
                _, _, result = self.check(bug(name="handle(2,0)"), base=base, revision="p", pr=pr, target=base)
                self.assertEqual(result["verdict"], "WARNING")
                self.assertTrue(result["bugs"][0]["reported_before"])

    def test_ignored_incomplete_branch_report_counts_when_the_next_batch_skips_it(self):
        self.check(base="z", revision="a")
        self.ignore(self.check(bug(), tlc_incomplete=True))
        self.assertEqual(self.check(base="docs", revision="p", pr=1, target="docs")[2]["verdict"], "PASS")
        _, _, result = self.check(bug(), base="a", revision="c")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertTrue(result["bugs"][0]["reported_before"])

    def test_ignore_during_first_incomplete_batch_before_a_branch_tip_exists(self):
        self.ignore(self.check(bug(), tlc_incomplete=True))
        self.assertEqual(self.check(bug(), revision="c")[2]["verdict"], "WARNING")

    def test_ignored_incomplete_report_does_not_rewrite_an_older_checked_pr_base(self):
        self.check(base="z", revision="a")
        self.ignore(self.check(bug(), tlc_incomplete=True))
        self.assertEqual(self.check(bug(), pr=1, target="a", revision="head")[2]["verdict"], "FAIL")
        self.assertEqual(self.check(bug(), pr=2, base="docs", target="docs", revision="head")[2]["verdict"], "WARNING")

    def test_dismissal_keeps_the_input_for_a_later_explicit_fix(self):
        for pr in (None, 1):
            with self.subTest(pr=pr):
                self.directory = self.root / f"ci-{pr}"
                self.ignore(self.check(bug(), pr=pr, target="a" if pr else None))
                if pr:
                    records.record_merge(self.directory, pr, "a", "b")
                _, ci, result = self.check(base="b", revision="c", pr=pr, target="b" if pr else None, fixed=FIXED)
                self.assertEqual(result["verdict"], "PASS")
                self.assertEqual(records.prior(ci), {})
                if pr:
                    records.record_merge(self.directory, pr, "b", "c")
                self.assertEqual(self.check(bug(), base="c", revision="d")[2]["verdict"], "FAIL")

    def test_partial_fix_cannot_turn_a_dismissal_into_a_verified_fix(self):
        self.ignore(self.check(bug(), bug(name="handle(2,0)")))
        self.check(base="b", revision="c", fixed=FIXED)
        self.assertEqual(self.check(bug(name="handle(2,0)"), base="c", revision="d")[2]["verdict"], "WARNING")

    def test_reopening_one_input_leaves_the_other_ignored_not_fixed(self):
        self.ignore(self.check(bug(), bug(name="handle(2,0)")))
        self.check(bug(), base="b", revision="c")
        self.check(base="c", revision="d", fixed=FIXED)
        self.assertEqual(self.check(bug(name="handle(2,0)"), base="d", revision="e")[2]["verdict"], "WARNING")

    def test_ignored_pr_input_can_be_verified_fixed_on_a_later_push(self):
        self.ignore(self.check(bug(), pr=1, target="a"))
        self.assertEqual(self.check(pr=1, target="a", revision="c", fixed=FIXED)[2]["verdict"], "PASS")
        records.record_merge(self.directory, 1, "a", "c")
        self.assertEqual(self.check(base="c", revision="d")[2]["verdict"], "PASS")
        self.assertEqual(self.check(bug(), base="d", revision="e")[2]["verdict"], "FAIL")

    def test_partial_pr_fixes_after_feedback_must_still_be_on_one_head(self):
        self.check(bug(), base="z", revision="a")
        self.ignore(self.check(bug(name="handle(2,0)"), pr=1, target="a"))
        self.check(pr=1, target="a", revision="c", fixed=FIXED_TWO)
        self.check(pr=1, target="a", revision="d", fixed=FIXED)
        _, _, result = self.check(bug(name="handle(2,0)"), pr=1, target="a", revision="e")
        self.assertEqual(result["verdict"], "WARNING")

    def test_partial_pr_fixes_on_different_pushes_do_not_clear_changed_merge_evidence(self):
        self.ignore(self.check(bug(), bug(name="handle(2,0)"), pr=1, target="a"))
        self.check(pr=1, target="a", revision="c", fixed=FIXED)
        self.check(pr=1, target="a", revision="d", fixed=FIXED_TWO)
        records.record_merge(self.directory, 1, "a", "merged", pr_revision="d")
        self.assertEqual(self.check(bug(), revision="merged")[2]["verdict"], "WARNING")

    def test_partial_pass_before_dismissal_stays_local_to_the_tested_head(self):
        for retry in (False, True):
            with self.subTest(retry=retry):
                self.directory = self.root / f"ci-{retry}"
                self.check(bug(), bug(name="handle(2,0)"), pr=1, target="a")
                partial = self.check(pr=1, target="a", revision="c", fixed=FIXED)
                self.assertEqual(self.ignore(partial)["verdict"], "PASS")
                if retry:
                    self.assertEqual(self.check(pr=1, target="a", revision="c")[2]["verdict"], "PASS")
                _, ci, result = self.check(pr=1, target="a", revision="d")
                self.assertEqual(result["verdict"], "FAIL")
                self.assertEqual(records.prior(ci), {"handle:zero": "handle(1,0)"})
                records.record_merge(self.directory, 1, "a", "landed", pr_revision="d")
                self.assertEqual(self.check(revision="landed", fixed=FIXED_TWO)[2]["verdict"], "WARNING")

    def test_silent_revert_to_a_dismissed_tree_after_a_verified_fix(self):
        self.ignore(self.check(bug()))
        self.check(bug(), base="b", revision="c")
        self.check(base="c", revision="d", fixed=FIXED)
        self.assertEqual(self.check(base="d", revision="b")[2]["verdict"], "FAIL")

    def test_return_to_a_dismissed_tree_after_a_partial_branch_fix(self):
        self.ignore(self.check(bug()))
        self.check(bug(name="handle(2,0)"), base="b", revision="c")
        self.check(base="c", revision="d", fixed=FIXED)
        # The second input passes, but this exact tree is known to fail the first.
        _, ci, result = self.check(base="d", revision="b", fixed=FIXED_TWO)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(records.prior(ci), {"handle:zero": "handle(1,0)"})
        self.assertEqual(self.check(bug(), base="b", revision="e")[2]["verdict"], "WARNING")

    def test_branch_dismissal_keeps_passes_already_verified_on_that_tree(self):
        self.check(bug(), bug(name="handle(2,0)"), base="z", revision="a")
        self.ignore(self.check(fixed=FIXED))
        self.check(bug(), base="b", revision="c")
        # Back on b, the first input already passed. Now the second passes too.
        self.assertEqual(self.check(base="c", revision="b", fixed=FIXED_TWO)[2]["verdict"], "PASS")
        self.assertEqual(self.check(bug(), base="b", revision="d")[2]["verdict"], "FAIL")

    def test_reopening_the_same_input_restores_its_exact_tree_evidence(self):
        self.ignore(self.check(bug()))
        self.check(bug("PRE_EXISTING", "both"), base="b", revision="c")
        revisit = self.check(base="c", revision="b", fixed=FIXED)[2]
        self.assertEqual(revisit["verdict"], "WARNING")
        self.assertIn("Conflicting", revisit["warnings"][0])
        self.check(base="b", revision="d", fixed=FIXED)
        self.assertEqual(self.check(base="d", revision="b")[2]["verdict"], "FAIL")

    def test_partial_fix_of_an_ignored_input_supersedes_an_older_pr_report(self):
        self.ignore(self.check(bug(), base="z", revision="a"))
        self.check(bug(), pr=1, target="a", revision="head")
        self.check(bug(name="handle(2,0)"), fixed=FIXED)
        records.record_merge(self.directory, 1, "b", "merged", pr_revision="head")
        self.assertEqual(self.check(base="b", revision="merged", fixed=FIXED_TWO)[2]["verdict"], "PASS")
        self.assertEqual(self.check(bug(), base="merged", revision="next")[2]["verdict"], "FAIL")

    def test_same_tree_recheck_cannot_erase_or_contradict_a_dismissed_reproduction(self):
        for fixed in (None, FIXED):
            with self.subTest(fixed=fixed):
                self.directory = self.root / ("quiet" if fixed is None else "conflict")
                self.ignore(self.check(bug(), pr=1, target="a"))
                records.record_merge(self.directory, 1, "a", "b")
                retry = self.check(fixed=fixed)[2]
                self.assertEqual(retry["verdict"], "WARNING" if fixed else "PASS")
                self.assertEqual(self.check(bug(), base="b", revision="c")[2]["verdict"], "WARNING")
                self.assertEqual(self.check(base="c", revision="d", fixed=FIXED)[2]["verdict"], "PASS")
                self.assertEqual(self.check(base="d", revision="b")[2]["verdict"], "FAIL")

    def test_retry_after_incomplete_branch_dismissal_does_not_fix_another_pr(self):
        self.check(bug(), base="z", revision="a")
        self.check(bug(name="handle(2,0)"), pr=2, target="a", revision="c")
        self.ignore(self.check(incomplete=True))
        self.assertEqual(self.check()[2]["verdict"], "PASS")
        records.record_merge(self.directory, 2, "b", "merged", pr_revision="c")
        self.assertEqual(self.check(base="b", revision="merged")[2]["verdict"], "WARNING")

    def test_all_inputs_are_visible_before_reviewing_carried_findings(self):
        self.check(bug(), bug(name="handle(2,0)"), pr=1, target="a")
        check = self.check(bug(name="handle(3,0)"), pr=1, target="a", revision="c")
        for name in ("handle(1,0)", "handle(2,0)", "handle(3,0)"):
            self.assertIn(name, (check[0] / "bugs.md").read_text())
            self.assertIn(name, json.dumps(check[2]["bugs"]))
        self.assertEqual(self.ignore(check)["verdict"], "PASS")

    def test_dismissal_on_incomplete_branch_revert_survives_retry(self):
        self.check()
        current = self.check(bug("UNKNOWN", "unverified"), base="b", revision="a", incomplete=True)
        self.assertEqual(self.ignore(current)["verdict"], "INCOMPLETE")
        self.assertEqual(self.check(base="b", revision="a")[2]["verdict"], "PASS")

    def test_timeout_cannot_be_ignored_even_with_two_dismissals(self):
        for order in ((0, 1), (1, 0)):
            with self.subTest(order=order):
                check = self.check(bug(), bug("UNKNOWN", "unverified", key="other"), tlc_incomplete=True)
                self.ignore(check, order[0])
                self.assertEqual(self.ignore(check, order[1])["verdict"], "INCOMPLETE")

    def test_reject_outdated_or_noncomparable_feedback(self):
        old = self.check(bug(), pr=1, target="a")
        current = self.check(bug(), pr=1, target="a", revision="c")
        empty = self.check(bug("UNKNOWN", "unverified"), pr=3, target="a", revision="a")
        records.begin(current[0], current[1], recheck=True)
        for value in (old, current, empty):
            with self.subTest(run=value[0]), self.assertRaises(ValueError):
                self.ignore(value)

    def test_same_id_different_evidence_is_not_the_reviewed_bug(self):
        original = self.check(bug(), pr=1, target="a")
        self.check(bug("PRE_EXISTING", "both", name="handle(2,0)"), base="z", revision="a")
        with self.assertRaisesRegex(ValueError, "target"):
            self.ignore(original)
        self.assertEqual(len(self.checks()), 2)

    def test_an_in_progress_branch_check_invalidates_old_feedback(self):
        original = self.check(bug(), pr=1, target="a")
        records.begin(self.root, records.context(self.directory, "a", "c", None, None))
        with self.assertRaisesRegex(ValueError, "target"):
            self.ignore(original)

    def test_reject_an_old_decision_after_checking_the_same_run_again(self):
        run, ci, result = self.check(bug(), pr=1, target="a")
        old = dict(ci)
        records.begin(run, ci, recheck=True)
        records.publish(run, ci, {"bugs": [bug(name="handle(2,0)")]}, review=False)
        with self.assertRaises(ValueError):
            self.ignore((run, old, result))
        self.assertEqual(json.loads((run / "ci-bugs.json").read_text())["verdict"], "FAIL")

    def test_invalid_feedback_does_not_change_the_record(self):
        run, ci, result = self.check(bug())
        fid = result["bugs"][0]["id"]
        for args in [(fid, " ", "test"), (fid, "alice", " "), ("BUG-unknown", "alice", "test")]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                records.ignore(run, ci, *args)
        (run / "ci-bugs.json").write_text("{}")
        with self.assertRaises(ValueError):
            records.ignore(run, ci, fid, "alice", "test")
        self.assertEqual(len(self.checks()), 1)

    def as_legacy_report(self, ci):
        # The original v2 run only had its attempt ID. The journal did not
        # track the branch check number or whether every input was shown.
        ci.pop("check")
        scope = f"last:{ci['pr']}"
        with sqlite3.connect(self.directory / "bugs.sqlite3") as db:
            latest = records._load(db, scope)
            latest.pop("branch_check", None)
            latest.pop("all_inputs_shown", None)
            records._store(db, scope, latest)

    def test_a_report_saved_before_feedback_support_needs_no_new_run(self):
        self.check(base="z", revision="a")
        run, ci, result = self.check(bug(), pr=1, target="a")
        self.as_legacy_report(ci)
        original = (run, ci, result)
        with patch.object(records, "_publish_files", side_effect=OSError), self.assertRaises(OSError):
            self.ignore(original)
        self.assertEqual(self.ignore(original)["verdict"], "PASS")
        self.assertEqual(len(self.checks()), 3)

    def test_cannot_dismiss_an_older_report_that_omitted_a_carried_input(self):
        self.check(bug(), bug(name="handle(2,0)"), base="z", revision="a")
        # Older reports showed only the first input when neither was retested.
        with patch.object(records, "_representative", side_effect=lambda rows: next(iter(rows))):
            original = self.check(pr=1, target="a")
        self.as_legacy_report(original[1])
        self.assertNotIn("handle(2,0)", (original[0] / "bugs.md").read_text())
        with self.assertRaisesRegex(ValueError, "inputs"):
            self.ignore(original)
        records.resume(original[0], original[1])
        self.assertNotIn("handle(2,0)", (original[0] / "bugs.md").read_text())
        with self.assertRaisesRegex(ValueError, "inputs"):
            self.ignore(original)
        self.assertEqual(len(self.checks()), 2)

    def test_older_reports_with_all_inputs_reproduced_can_be_reviewed(self):
        original = self.check(bug(), bug(name="handle(2,0)"), pr=1, target="a")
        self.as_legacy_report(original[1])
        self.assertEqual(self.ignore(original)["verdict"], "PASS")

    def test_old_inference_cannot_hide_the_only_carried_input(self):
        self.check(bug(), base="z", revision="a")
        original = self.check(bug("UNKNOWN", "unverified"), pr=1, target="a")
        self.as_legacy_report(original[1])
        with self.assertRaisesRegex(ValueError, "inputs"):
            self.ignore(original)

    def test_retry_after_interrupted_publication_restores_one_decision(self):
        original = self.check(bug())
        run, ci, result = original
        with patch.object(records, "_publish_files", side_effect=OSError), self.assertRaises(OSError):
            self.ignore(original)
        before = self.checks()
        self.assertEqual(len(before), 2)
        with self.assertRaises(ValueError):
            records.ignore(run, ci, result["bugs"][0]["id"], "alice", "Different")
        self.assertEqual(self.ignore(original)["verdict"], "PASS")
        self.assertEqual(self.checks(), before)
        self.assertEqual(json.loads((run / "ci-bugs.json").read_text()), before[-1][0])
        self.assertEqual((run / "bugs.md").read_text().count("Expected behavior"), 1)

    def test_recover_saved_pr_decision_after_unrelated_branch_feedback(self):
        branch = self.check(bug(key="other"), base="z", revision="a")
        pr = self.check(bug(), pr=1, target="a")
        with patch.object(records, "_publish_files", side_effect=OSError), self.assertRaises(OSError):
            self.ignore(pr)
        self.ignore(branch)
        self.assertEqual(self.ignore(pr)["verdict"], "WARNING")
        self.assertEqual(len(self.checks()), 4)
        with self.assertRaisesRegex(ValueError, "target"):
            self.ignore(pr, 1)

    def test_branch_feedback_does_not_revoke_an_accepted_pr_decision(self):
        for retry in (False, True):
            with self.subTest(retry=retry):
                self.directory = self.root / f"ci-{retry}"
                branch = self.check(bug(key="other"), base="z", revision="a")
                pr = self.check(bug(), pr=1, target="a")
                self.assertEqual(self.ignore(pr)["verdict"], "WARNING")
                self.assertEqual(self.ignore(branch)["verdict"], "PASS")
                if retry:
                    self.assertEqual(self.check(pr=1, target="a")[2]["verdict"], "PASS")
                records.record_merge(self.directory, 1, "a", "b")
                self.assertEqual(self.check(base="b", revision="c")[2]["verdict"], "PASS")

    def test_new_inference_keeps_all_earlier_inputs_visible_without_claiming_a_retest(self):
        self.check(bug(), bug(name="handle(2,0)"), base="z", revision="a")
        suspected = dict(bug("UNKNOWN", "unverified"), detail="The new path also looks unsafe.")
        run, _, result = self.check(suspected, pr=1, target="a")
        (finding,) = result["bugs"]
        self.assertNotIn("test", finding)
        for text in (finding["detail"], (run / "bugs.md").read_text()):
            self.assertIn(suspected["detail"], text)
            self.assertIn("handle(1,0)", text)
            self.assertIn("handle(2,0)", text)

    def test_feedback_is_literal_markdown_outside_the_open_findings_list(self):
        run, ci, result = self.check(bug(), bug(key="other"))
        reason = "Expected.\n```\n# Not a heading\n\n- Not a finding"
        records.ignore(run, ci, result["bugs"][0]["id"], "alice", reason)
        text = (run / "bugs.md").read_text()
        findings, feedback = text.split("\n\n## Ignored findings\n\n")
        self.assertIn(result["bugs"][1]["id"], findings)
        self.assertIn(result["bugs"][0]["id"], feedback)
        self.assertTrue(all(line.startswith("    ") for line in feedback.splitlines() if line.strip()))
        self.assertIn("# Not a heading", feedback)
