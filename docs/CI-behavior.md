# Incremental CI behavior

With [bug history](../research/ci-evolution/workflow/README.md#save-findings-for-ci) enabled,
a check fails if it reproduces an unreported bug, even if the PR didn't introduce it.

A bug is **known** if Specular already reported it on the target branch or in a PR that has since merged into that branch.

If the workflow stops early or the model fails to parse, the result is `INCOMPLETE`.
Otherwise, when several rows apply, the first result in this list wins: `FAIL`, `INCOMPLETE`, `WARNING`, `PASS`.

“Not run” means GitHub skipped the check.

| Scenario | Expected result | Tests |
|---|---|---|
| The PR is a draft, or a newer commit is already on the PR. | Not run. | [`test_draft_pr_is_not_run`](../tests/e2e/test_github_ci.py), [`test_event_for_an_older_pr_commit_is_not_run`](../tests/e2e/test_github_ci.py) |
| A PR changes only ignored paths, or all changes since the branch's last check match those paths. | Not run. The next branch check covers the skipped changes. | [`test_pr_changing_only_ignored_paths_is_not_run`](../tests/e2e/test_github_ci.py), [`test_push_of_only_ignored_paths_is_not_run_and_the_next_check_covers_it`](../tests/e2e/test_github_ci.py) |
| A PR does not merge cleanly into its target branch. | Not run. The summary lists the conflicting files. | [`test_pr_that_does_not_merge_cleanly_is_not_run`](../tests/e2e/test_github_ci.py) |
| The target branch has commits its model has not checked, for example after an unfinished check. | The PR check starts from the model and covers those commits too. After the merge, the branch reuses its result. | [`test_workflow_pr_on_a_target_ahead_of_the_model_is_reused_after_the_merge`](../tests/e2e/test_github_ci.py), [`test_pr_on_a_target_ahead_of_the_model_is_reusable_after_the_merge`](../research/ci-evolution/workflow/test_bug_records.py) |
| The check finishes with no open findings or review flags. | `PASS` | [`test_ci_recheck_does_not_inherit_a_removed_validation`](../research/ci-evolution/workflow/test_run.py) |
| A test reproduces a previously unreported bug on the new code, whether or not it also fails on the old code. | `FAIL` | [`test_first_reproduction_blocks_regardless_of_origin`](../research/ci-evolution/workflow/test_bug_records.py) |
| Code review or TLC suggests a bug, but no test reproduces it in the program. | `WARNING` | [`test_known_bug_and_unverified_first_report_are_distinct_warnings`](../research/ci-evolution/workflow/test_bug_records.py) |
| The same PR gets another push. The check no longer mentions the bug that failed the PR. | `FAIL` until the fix is verified or the bug is ignored. | [`test_rechecks_and_new_pushes_keep_failure`](../research/ci-evolution/workflow/test_bug_records.py) |
| Only another unmerged PR reported the bug. This PR reproduces it too. | `FAIL`, even if both PRs have identical code. | [`test_pr_failures_stay_private_even_for_identical_revisions`](../research/ci-evolution/workflow/test_bug_records.py) |
| The target branch or a merged PR already reported the open bug. | `WARNING`, even if the latest check does not mention it. | [`test_target_report_then_recurrence`](../research/ci-evolution/workflow/test_bug_records.py), [`test_exact_revision_is_reusable_only_after_a_verified_merge`](../research/ci-evolution/workflow/test_bug_records.py) |
| A different input triggers the same known bug. | `WARNING`. Keep both inputs to check the fix. | [`test_reported_key_warns_regardless_of_input_or_old_test_result`](../research/ci-evolution/workflow/test_bug_records.py), [`test_repeat_observation_keeps_both_triggers_until_each_is_resolved`](../research/ci-evolution/workflow/test_bug_records.py) |
| The update makes a reproduced bug much easier to trigger. | `FAIL`. Treat it as new. | [`test_changed_risk_and_uncertain_matches_count_as_new`](../research/ci-evolution/workflow/test_bug_records.py) |
| A test reproduces a bug, but it is unclear whether it matches a known bug. | `FAIL`. Treat it as new. | [`test_changed_risk_and_uncertain_matches_count_as_new`](../research/ci-evolution/workflow/test_bug_records.py) |
| Only one of two inputs that triggered a known bug now passes. | `WARNING`. The bug is still open. | [`test_new_pr_head_can_fix_either_trigger_but_not_both`](../research/ci-evolution/workflow/test_bug_records.py) |
| All recorded inputs pass on the same PR revision, or the affected feature was removed. | `PASS` once verified. | [`test_one_push_can_close_all_known_triggers`](../research/ci-evolution/workflow/test_bug_records.py), [`test_feature_removed_is_a_fix`](../research/ci-evolution/workflow/test_bug_records.py) |
| A bug returns after a verified fix. | `FAIL`. Treat it as new. | [`test_target_report_then_recurrence`](../research/ci-evolution/workflow/test_bug_records.py) |
| After a verified fix, the PR returns to the exact revision where the bug was reproduced. | `FAIL` even if the latest check does not mention it. | [`test_returning_to_a_reproduced_warning_after_a_fix_is_a_recurrence`](../research/ci-evolution/workflow/test_bug_records.py) |
| A developer ignores the only finding. | `PASS` without rerunning the agent or TLC. Ignoring a bug is not a fix. | [`test_ignore_is_audited_and_does_not_launch_an_agent`](../research/ci-evolution/workflow/test_run.py) |
| A writer [dismisses a finding on GitHub](Usage.md#dismiss-a-finding-on-a-github-pr). | Update the PR comment, report and commit status. Reuse the revised verdict on the same checked code. | [`test_ignore_comment_updates_the_report_reuse_and_merge_without_running_an_agent`](../tests/e2e/test_github_ci.py) |
| Feedback arrives for a different PR, head, target or check attempt. | Reject it without replacing the current result. | [`test_ignore_rejects_stale_feedback_and_preserves_other_findings_and_review_notes`](../tests/e2e/test_github_ci.py) |
| The job stops after saving the decision. | Retrying the same dismissal finishes the update without recording it twice. | [`test_retry_ignore_after_workflow_saved_the_decision`](../tests/e2e/test_github_ci.py) |
| A later push to that PR does not reproduce the ignored bug. | `PASS` | [`test_later_push_recognizes_the_reviewed_bug_without_hiding_it`](../research/ci-evolution/workflow/test_feedback.py) |
| A later push reproduces the ignored bug with the same or a different input. | `WARNING`. A regression, much easier trigger or uncertain match still fails. | [`test_later_push_recognizes_the_reviewed_bug_without_hiding_it`](../research/ci-evolution/workflow/test_feedback.py), [`test_a_changed_risk_or_uncertain_match_still_blocks_later_pushes`](../research/ci-evolution/workflow/test_feedback.py), [`test_ignored_bug_returns_after_a_verified_fix_on_this_pr`](../research/ci-evolution/workflow/test_feedback.py) |
| A different PR reproduces a bug ignored only on an unmerged PR. | `FAIL`. The other PR’s decision does not apply. | [`test_pr_feedback_does_not_suppress_another_pr_with_the_same_tree`](../research/ci-evolution/workflow/test_feedback.py) |
| The exact reviewed code merges against the same target revision. | The ignore decision carries over to the target branch. | [`test_exact_merge_applies_the_decision_only_to_the_merged_tree`](../research/ci-evolution/workflow/test_feedback.py) |
| The merged code differs or the target moved. | Keep the findings, not the ignore decision. Check the merged code. | [`test_changed_merge_carries_pr_reports_without_the_dismissal`](../research/ci-evolution/workflow/test_feedback.py) |
| A developer tries to ignore a finding from an outdated check. | Reject the request. Leave the latest result unchanged. | [`test_reject_outdated_or_noncomparable_feedback`](../research/ci-evolution/workflow/test_feedback.py) |
| A later push reproduces both the ignored bug and a different, previously unreported bug. | `FAIL` for the new bug. The ignored bug gets a warning. | [`test_a_different_bug_still_blocks_the_pr`](../research/ci-evolution/workflow/test_feedback.py) |
| The model cannot be parsed, or the run hits its cost limit with work left. | `INCOMPLETE` | [`test_failed_optional_check_does_not_hide_real_regression`](../research/ci-evolution/workflow/test_run.py), [`test_stop_before_the_next_step_and_continue_with_a_higher_limit`](../research/ci-evolution/workflow/test_limit.py) |
| No valid TLC check finishes and no bug would otherwise fail the check. | `INCOMPLETE`. Do not close earlier findings. | [`test_no_tlc_evidence_cannot_close_or_pass`](../research/ci-evolution/workflow/test_bug_records.py) |
| The model parses and a real test reproduces a new bug, but TLC times out or an optional check fails. | `FAIL`. The reproduction still counts. | [`test_missing_tlc_evidence_does_not_hide_reproduced_regression`](../research/ci-evolution/workflow/test_run.py), [`test_failed_optional_check_does_not_hide_real_regression`](../research/ci-evolution/workflow/test_run.py) |
| Only an optional project check fails. | `WARNING` | [`test_unavailable_optional_tool_warns_in_ci`](../research/ci-evolution/workflow/test_run.py) |
| A developer ignores the last bug, but a review flag or unfinished check remains. | Keep `WARNING` or `INCOMPLETE`, respectively. | [`test_cannot_clear_other_warnings_or_incomplete_work`](../research/ci-evolution/workflow/test_feedback.py) |
