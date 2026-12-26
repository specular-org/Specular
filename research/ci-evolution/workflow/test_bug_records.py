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

    def test_only_reproduced_regressions_block(self):
        for pr, (origin, proof, expected) in enumerate(
            [
                ("INTRODUCED", "new_only", "FAIL"),
                ("NEWLY_EXPOSED", "new_only", "FAIL"),
                ("INTRODUCED", "new_feature", "FAIL"),
                ("INTRODUCED", "unverified", "WARNING"),
                ("UNKNOWN", "unverified", "WARNING"),
                ("PRE_EXISTING", "both", "WARNING"),
                ("NEWLY_EXPOSED", "new_feature", "FAIL"),
            ],
            1,
        ):
            with self.subTest(origin=origin, proof=proof):
                base = f"base-{pr}"
                result = self.publish([bug(origin, proof)], pr=pr, revision=f"head-{pr}", base=base, target=base)
                self.assertEqual(result["verdict"], expected)

    def test_unmerged_bug_retained_but_not_inherited_by_unrelated_pr(self):
        first = self.publish([bug()], pr=1, target="a")
        self.assertEqual(self.publish([], pr=2, revision="other", target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([], revision="c")["verdict"], "PASS")
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            row = db.execute("SELECT result FROM checks WHERE run_id = ?", (first["run_id"],)).fetchone()
        self.assertEqual(json.loads(row[0]), first)

    def test_pr_can_discover_baseline_bug_but_cannot_close_it_for_main(self):
        first = self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a")
        fixed = FIXED
        self.assertEqual(self.publish([], pr=2, revision="fixed", target="a", fixed=fixed)["verdict"], "PASS")
        carried = self.publish([], revision="c")
        self.assertEqual(carried["verdict"], "WARNING")
        self.assertEqual(carried["bugs"][0]["id"], first["bugs"][0]["id"])
        self.assertEqual(self.publish([], base="c", revision="d", fixed=fixed)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="d", revision="e")["verdict"], "PASS")
        self.assertEqual(self.publish([bug()], base="e", revision="f")["verdict"], "FAIL")

    def test_wrong_base_cannot_blame_pr(self):
        self.assertEqual(self.publish([], pr=3, target="newer")["verdict"], "WARNING")
        result = self.publish([bug()], pr=3, target="newer")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(result["bugs"][0]["origin"], "UNKNOWN")

    def test_mixed_and_unfinished(self):
        self.assertEqual(self.publish([], review=True, pr=1, target="a")["verdict"], "WARNING")
        mixed = self.publish([bug("UNKNOWN", "unverified", "retry:twice"), bug()])
        self.assertEqual(mixed["verdict"], "FAIL")
        self.assertEqual(len(mixed["bugs"]), 2)

    def test_wrong_base_cannot_close_a_known_bug(self):
        self.publish([bug()])
        result = self.publish([], pr=4, target="b", revision="c", fixed=FIXED)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertTrue(result["warnings"])
        self.assertEqual(len(result["bugs"]), 1)

    def test_conflicting_results_for_the_same_trigger_warn_in_either_order(self):
        for revision, first, second in [
            ("d", bug(), bug("PRE_EXISTING", "both")),
            ("f", bug("PRE_EXISTING", "both"), bug()),
        ]:
            self.publish([first], revision=revision)
            result = self.publish([second], revision=revision)
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual(result["bugs"][0]["origin"], "UNKNOWN")
            self.assertEqual(self.publish([bug()], revision=revision)["verdict"], "WARNING")
            self.assertEqual(self.publish([], revision=revision)["verdict"], "WARNING")

    def test_same_revision_keeps_failure_and_new_push_keeps_warning(self):
        for opts in ({"pr": 1, "target": "a"}, {}):
            with self.subTest(opts=opts):
                first = self.publish([bug()], **opts)
                self.assertEqual(self.publish([], **opts)["verdict"], "FAIL")
                self.assertEqual(self.publish([bug("UNKNOWN", "unverified")], **opts)["verdict"], "FAIL")
                if opts:
                    later = self.publish([], revision="c", **opts)
                    self.assertEqual(later["verdict"], "WARNING")
                    self.assertEqual(later["bugs"][0]["id"], first["bugs"][0]["id"])

    def test_pr_history_tracks_the_actual_base(self):
        self.publish([bug()])
        self.assertEqual(self.publish([], pr=2, revision="other", target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="b", revision="c", pr=3, target="b")["verdict"], "WARNING")

    def test_exact_revision_is_reusable_and_a_stale_comparison_does_not_replace_it(self):
        self.publish([bug()], pr=8, target="a")
        self.assertEqual(self.publish([], base="old", pr=8, target="a")["verdict"], "WARNING")
        self.assertEqual(self.publish([], pr=8, target="a")["verdict"], "FAIL")
        self.assertEqual(self.publish([])["verdict"], "FAIL")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

    def test_recurrence_after_fix_survives_recheck(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c", fixed=FIXED)
        opts = dict(base="c", revision="d", pr=2, target="c")
        self.publish([bug("INTRODUCED", "unverified")], **opts)
        self.assertEqual(self.publish([], **opts)["verdict"], "WARNING")

    def test_reused_pr_inherits_late_discovery_on_its_base(self):
        self.publish([], pr=1, target="a")
        self.publish([bug("PRE_EXISTING", "both")], pr=2, revision="x", target="a")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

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

    def test_late_base_evidence_reaches_descendants_unless_fixed(self):
        self.publish([])
        self.publish([], base="b", revision="c")
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a", revision="x")
        for base in ("b", "c", "docs"):
            self.assertEqual(self.publish([], base=base, revision="p-" + base, pr=2, target=base)["verdict"], "WARNING")
        self.publish([], base="c", revision="d", fixed=FIXED)
        self.assertEqual(self.publish([], base="d", revision="e")["verdict"], "PASS")

    def test_incomplete_reproduction_supersedes_a_previous_fix(self):
        self.publish([bug()], base="z", revision="a")
        self.publish([], fixed=FIXED)
        self.publish([bug()], incomplete=True)
        self.assertEqual(self.publish([])["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

    def test_no_failure_outcomes_agree(self):
        for i, proofs in enumerate([("new_only", "new_feature"), ("new_feature", "new_only")]):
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

    def test_first_pr_can_establish_old_bug_before_any_branch_check(self):
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a")
        self.assertEqual(self.publish([], base="docs", revision="c", pr=2, target="docs")["verdict"], "WARNING")

    def test_new_baseline_evidence_on_skipped_commit_reaches_next_skipped_commit(self):
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="docs", revision="x", pr=2, target="docs")
        result = self.publish([], base="docs2", revision="y", pr=3, target="docs2")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="docs2", revision="c", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], base="docs3", revision="d")["verdict"], "PASS")

    def test_fix_cannot_hide_different_reproduction_on_same_revision(self):
        self.publish([bug()])
        other = bug()
        other["test"]["name"] = "handle(2,0)"
        self.assertEqual(self.publish([other], base="b", revision="c")["verdict"], "FAIL")
        self.assertEqual(self.publish([], base="b", revision="c", fixed=FIXED)["verdict"], "FAIL")

    def test_incomplete_evidence_can_contradict_a_later_fix(self):
        self.publish([bug()], incomplete=True)
        self.assertEqual(self.publish([], fixed=FIXED)["verdict"], "WARNING")

    def test_incomplete_pr_keeps_reproduced_base_observations(self):
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a", incomplete=True)
        self.assertEqual(self.publish([], pr=2, target="a", revision="x")["verdict"], "WARNING")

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
                self.assertEqual(partial["verdict"], "WARNING")
                self.assertEqual(partial["bugs"][0]["id"], first["bugs"][0]["id"])
                self.assertEqual(
                    records.prior(records.context(self.ci, "a", "c", 1, "a")), {"handle:zero": "handle(2,0)"}
                )
                self.assertEqual(self.publish([], revision="d", fixed=FIXED_TWO, **opts)["verdict"], "PASS")

    def test_one_report_can_fix_a_sibling_and_reproduce_another_input(self):
        old = bug("PRE_EXISTING", "both")
        other = bug("PRE_EXISTING", "both", name="handle(2,0)")
        self.publish([old, other], pr=1, target="a")
        result = self.publish([other], revision="c", pr=2, target="a", fixed=FIXED)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertNotIn("warnings", result)
        ci = records.context(self.ci, "a", "c", 2, "a")
        self.assertEqual(records.prior(ci), {"handle:zero": "handle(2,0)"})

    def test_one_regression_and_one_old_trigger_count_as_one_regression(self):
        old, new = bug("PRE_EXISTING", "both"), bug(name="handle(2,0)")
        findings = [old, new]
        result = self.publish(findings, pr=1, target="a")
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual([b["test"] for b in result["bugs"]], [new["test"]])
        self.assertEqual(records.prior(records.context(self.ci, "a", "x", 2, "a")), {"handle:zero": "handle(1,0)"})
        for text in (records.markdown({"bugs": findings}), (self.root / "run-1/bugs.md").read_text()):
            self.assertIn("INTRODUCED: 1", text)
            self.assertIn("PRE_EXISTING: 0", text)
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
        self.publish([bug("PRE_EXISTING", "both")], revision="other", pr=2, target="a")
        self.assertEqual(self.publish([], pr=1, target="a", fixed=FIXED)["verdict"], "PASS")
        self.assertEqual(self.publish([], pr=1, target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([])["verdict"], "PASS")

    def test_new_inference_updates_report_not_the_required_test(self):
        opts = {"pr": 1, "target": "a"}
        first = self.publish([bug()], **opts)
        fresh = dict(
            bug("INTRODUCED", "unverified"), title="New location", detail="service.py:42 still divides by zero."
        )
        result = self.publish([fresh], revision="c", **opts)
        self.assertEqual(result["verdict"], "WARNING")
        (finding,) = result["bugs"]
        self.assertEqual(finding["id"], first["bugs"][0]["id"])
        self.assertNotIn("test", finding)
        for field in ("title", "detail", "origin"):
            self.assertEqual(finding[field], fresh[field])
            self.assertIn(fresh[field], (self.root / "run-2/bugs.md").read_text())
        self.assertEqual(self.publish([], revision="d", fixed=FIXED, **opts)["verdict"], "PASS")

    def test_retargeting_to_a_known_trigger_is_stable_on_first_check(self):
        self.publish([bug()], pr=1, target="a")
        self.publish([bug()], revision="main")
        for _ in range(2):
            result = self.publish([], base="main", revision="c", pr=1, target="main")
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual(result["bugs"][0]["origin"], "PRE_EXISTING")

    def test_old_bug_reproduced_on_the_pr_is_not_just_an_inherited_warning(self):
        old = bug("PRE_EXISTING", "both")
        self.publish([old, bug(name="handle(2,0)")], pr=1, revision="head", target="a")
        self.publish([], pr=2, revision="other", target="a")
        self.publish([], fixed=FIXED)
        result = self.publish([], base="b", revision="next", pr=1, target="b", fixed=FIXED_TWO)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="b", revision="clean", pr=2, target="b")["verdict"], "PASS")
        self.assertEqual(self.publish([], base="b", revision="done", pr=1, target="b", fixed=FIXED)["verdict"], "PASS")

    def test_base_fix_does_not_settle_an_independent_pr_reproduction(self):
        self.publish([bug(), bug(name="handle(2,0)")], pr=1, revision="head", target="a")
        self.publish([bug()])
        for pr in (1, 2):
            self.publish([], base="b", revision=f"quiet-{pr}", pr=pr, target="b")
        self.publish([], base="b", revision="c", fixed=FIXED)
        result = self.publish([], base="c", revision="next", pr=1, target="c", fixed=FIXED_TWO)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(records.prior(records.context(self.ci, "c", "next", 1, "c")), {"handle:zero": "handle(1,0)"})
        self.assertEqual(self.publish([], base="c", revision="other", pr=2, target="c")["verdict"], "PASS")

    def test_two_triggers_keep_independent_evidence(self):
        self.publish([bug()], pr=1, target="a")
        other = bug("PRE_EXISTING", "both")
        other["test"]["name"] = "handle(2,0)"
        self.publish([other], pr=1, target="a")
        self.assertEqual(records.prior(records.context(self.ci, "a", "c", 2, "a")), {"handle:zero": "handle(2,0)"})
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
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(records.prior(records.context(self.ci, "a", "c", 1, "a")), {"handle:zero": "handle(1,0)"})

    def test_new_pr_head_can_fix_either_trigger_but_not_both(self):
        self.publish([bug(name="handle(2,0)")], base="z", revision="a")
        for pr, fixed, remaining in [(1, FIXED_TWO, "handle(1,0)"), (2, FIXED, "handle(2,0)")]:
            with self.subTest(pr=pr):
                first = self.publish([bug()], revision=f"head-{pr}", pr=pr, target="a")
                self.assertEqual(first["verdict"], "FAIL")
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
        self.assertNotIn("warnings", result)
        self.assertEqual([b["test"]["name"] for b in result["bugs"]], ["handle(2,0)"])
        self.assertEqual(self.publish([], **opts)["verdict"], "FAIL")
        self.assertEqual(self.publish([], fixed=FIXED_TWO, **opts)["verdict"], "WARNING")
        self.assertEqual(self.publish([], **opts)["verdict"], "WARNING")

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
        self.publish([other], base="b", revision="late", pr=1, target="b")
        self.assertEqual(self.publish([], base="c", revision="d")["verdict"], "WARNING")
        self.assertEqual(records.prior(records.context(self.ci, "d", "e", None, None)), {"handle:zero": "handle(2,0)"})
        self.assertEqual(self.publish([], base="d", revision="e", fixed=FIXED_TWO)["verdict"], "PASS")

    def test_skipped_and_merged_triggers_remain_independent(self):
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="docs", revision="x", pr=1, target="docs")
        self.publish([bug(name="handle(2,0)")], base="b", revision="y", pr=2, target="b")
        self.publish([], base="b", revision="y")
        result = self.publish([], base="docs2", revision="z", fixed=FIXED)
        self.assertEqual(result["verdict"], "WARNING")
        self.assertNotIn("warnings", result)
        self.assertEqual(self.publish([], base="z", revision="done", fixed=FIXED_TWO)["verdict"], "PASS")

    def test_incompatible_prototype_journal_cannot_silently_pass(self):
        self.ci.mkdir()
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            records._init(db)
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
        self.publish([bug("PRE_EXISTING", "both")], pr=2, target="a", revision="x")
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

    def test_batch_includes_evidence_from_skipped_intermediate_revision(self):
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="docs", revision="x", pr=1, target="docs")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="c", revision="d")["verdict"], "WARNING")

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

    def test_late_evidence_on_a_skipped_pr_tree_reaches_later_skips(self):
        self.publish([], revision="stack", pr=1, target="a")
        self.publish([])
        self.publish([bug("PRE_EXISTING", "both")], base="stack", revision="other", pr=2, target="stack")
        result = self.publish([], base="docs", revision="later", pr=3, target="docs")
        self.assertEqual(result["verdict"], "WARNING")

    def test_interrupted_revert_keeps_both_branch_and_revert_evidence(self):
        self.publish([])
        self.publish([bug("UNKNOWN", "unverified", key="existing")], base="b", revision="c")
        self.publish([bug()], base="c", revision="b", pr=1, target="c")
        records.begin(self.root, records.context(self.ci, "c", "b", None, None))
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
                    self.assertEqual(result["bugs"][0]["origin"], "UNKNOWN")
                self.assertEqual(self.publish([], revision="other", pr=1, target="a")["verdict"], "PASS")

    def test_branch_interruption_before_publication_keeps_known_pr_evidence(self):
        self.publish([])
        self.publish([bug(key="unrelated")], base="b", revision="unmerged", pr=2, target="b")
        first = self.publish([bug()], base="b", revision="merged", pr=1, target="b")
        records.begin(self.root, records.context(self.ci, "b", "merged", None, None))
        with sqlite3.connect(self.ci / "bugs.sqlite3") as db:
            self.assertEqual(records._load(db, "branch-tip"), "rev:b")
        self.assertEqual(self.publish([], base="b", revision="other", pr=3, target="b")["verdict"], "PASS")
        for opts in (dict(base="docs", revision="next", pr=4, target="docs"), dict(base="b", revision="batch")):
            result = self.publish([], **opts)
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual([b["id"] for b in result["bugs"]], [first["bugs"][0]["id"]])
        self.assertEqual(self.publish([], base="batch", revision="done", fixed=FIXED)["verdict"], "PASS")

    def test_incomplete_branch_carries_only_the_checked_pr_through_skips(self):
        self.publish([])
        self.publish([bug(key="unrelated")], base="b", revision="unmerged", pr=2, target="b")
        first = self.publish([bug()], base="b", revision="p", pr=1, target="b")
        self.publish([], base="b", revision="q", pr=1, target="b")
        result = self.publish([], base="b", revision="q", fixed=FIXED, incomplete=True)
        self.assertEqual(result["verdict"], "INCOMPLETE")
        self.assertEqual(self.publish([], base="b", revision="other", pr=3, target="b")["verdict"], "PASS")
        for base in ("docs", "docs2"):
            result = self.publish([], base=base, revision="p-" + base, pr=4, target=base)
            self.assertEqual(result["verdict"], "WARNING")
            self.assertEqual([b["id"] for b in result["bugs"]], [first["bugs"][0]["id"]])
        self.assertEqual(self.publish([], base="b", revision="batch")["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="batch", revision="done", fixed=FIXED)["verdict"], "PASS")

    def test_incomplete_branch_keeps_direct_pr_failure_for_skipped_base(self):
        self.publish([bug()], pr=1, target="a")
        ci = records.context(self.ci, "a", "b", None, None)
        records.begin(self.root, ci)
        result = records.publish(self.root, ci, {"bugs": [], "fixed": FIXED}, review=True, tlc_incomplete=True)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(self.publish([], base="docs", revision="next", pr=2, target="docs")["verdict"], "WARNING")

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
            self.assertEqual(records._load(db, "parent:rev:docs"), {"revision": "rev:b"})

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
        self.publish([bug("PRE_EXISTING", "both")], pr=9, revision="baseline-observation", target="a")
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

    def test_identical_revisions_never_fail(self):
        self.assertEqual(self.publish([bug()], revision="a")["verdict"], "WARNING")

    def test_reverting_an_unmerged_pr_to_its_base_does_not_taint_main(self):
        self.publish([bug()], pr=5, target="a")
        self.publish([], revision="a", pr=5, target="a")
        self.assertEqual(self.publish([], revision="other", pr=6, target="a")["verdict"], "PASS")

    def test_empty_push_preserves_unresolved_evidence_only_for_the_same_pr(self):
        self.publish([bug()], pr=5, target="a")
        self.publish([], revision="a", pr=5, target="a")
        self.assertEqual(self.publish([], revision="other", pr=6, target="a")["verdict"], "PASS")
        self.assertEqual(self.publish([], revision="next", pr=5, target="a")["verdict"], "WARNING")
        self.assertEqual(self.publish([], revision="final", pr=5, target="a", fixed=FIXED)["verdict"], "PASS")

    def test_empty_pr_cannot_add_an_inferred_bug_to_main(self):
        result = self.publish([bug("UNKNOWN", "unverified")], revision="a", pr=5, target="a")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], revision="other", pr=6, target="a")["verdict"], "PASS")

    def test_identical_pr_can_prove_another_baseline_input_without_blame(self):
        self.publish([bug()])
        other = bug("PRE_EXISTING", "both", name="handle(2,0)")
        result = self.publish([other], base="b", revision="b", pr=1, target="b")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="b", revision="d", fixed=FIXED)["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="d", revision="e", fixed=FIXED_TWO)["verdict"], "PASS")

    def test_late_pr_cannot_reparent_an_already_checked_branch_tree(self):
        self.publish([bug()])
        self.publish([], base="b", revision="c")
        self.publish([], revision="c", pr=5, target="a")
        self.assertEqual(self.publish([], base="c", revision="d", pr=6, target="c")["verdict"], "WARNING")

    def test_pr_revert_observations_are_private_until_checked_on_branch(self):
        self.publish([])
        self.publish([bug("UNKNOWN", "unverified")], base="b", revision="a", pr=1, target="b")
        self.assertEqual(self.publish([], base="b", revision="c", pr=2, target="b")["verdict"], "PASS")
        self.publish([], base="b", revision="a")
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
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(self.publish([], base="b", revision="c")["verdict"], "WARNING")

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
        self.assertEqual(self.publish([], pr=1, target="a", fixed=FIXED)["verdict"], "WARNING")
        self.assertEqual(self.publish([], pr=1, target="a")["verdict"], "WARNING")
        self.assertEqual(self.publish([], revision="c", pr=1, target="a", fixed=FIXED)["verdict"], "PASS")

    def test_shared_base_disagreement_is_not_a_new_regression(self):
        self.publish([bug("PRE_EXISTING", "both")], pr=1, target="a")
        result = self.publish([bug()], pr=2, revision="c", target="a")
        self.assertEqual(result["verdict"], "WARNING")
        self.assertEqual(result["bugs"][0]["origin"], "UNKNOWN")
        self.assertEqual(self.publish([bug()], base="b", revision="d")["verdict"], "WARNING")

    def test_same_code_cannot_fix_a_reproduced_baseline_bug(self):
        self.publish([bug("PRE_EXISTING", "both")])
        self.assertEqual(self.publish([], fixed=FIXED)["verdict"], "WARNING")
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

    def test_invalid_or_unsubstantiated_result(self):
        for value in [
            {},
            {"bugs": [bug(), bug()]},
            {"bugs": [bug(), bug("UNKNOWN", "unverified")]},
            {"bugs": [bug("UNKNOWN", "unverified"), bug()]},
            {"bugs": [bug()], "fixed": {"handle:zero": [FIXED_TWO["handle:zero"], FIXED["handle:zero"]]}},
            {"bugs": [bug("PRE_EXISTING")]},
            {"bugs": [dict(bug(), test="build failed")]},
            {"bugs": [dict(bug(), test={"name": "test", "old": "timeout", "new": "reproduced"})]},
            {"bugs": [dict(bug(), test={"name": "test", "old": "pass", "new": "error"})]},
            {"bugs": [bug()], "fixed": FIXED},
            {"bugs": [dict(bug(), effect="fail")]},
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                records.parse(json.dumps(value))
