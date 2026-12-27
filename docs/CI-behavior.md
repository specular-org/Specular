# Incremental CI behavior

With [bug history](../research/ci-evolution/workflow/README.md#save-findings-for-ci) enabled,
a check fails if it reproduces an unreported bug, even if the PR didn't introduce it.

A bug is **known** if Specular already reported it on the target branch or in a PR that has since merged into that branch.

If the workflow stops early or the model fails to parse, the result is `INCOMPLETE`.
Otherwise, when several rows apply, the first result in this list wins: `FAIL`, `INCOMPLETE`, `WARNING`, `PASS`.

“Not run” means GitHub skipped the check.

| Scenario | Expected result | Tests |
|---|---|---|
| The PR is a draft, or a newer commit is already on the PR. | Not run. | [1](../tests/e2e/test_github_ci.py#L910), [2](../tests/e2e/test_github_ci.py#L974) |
| A PR changes only ignored paths, or all changes since the branch's last check match those paths. | Not run. The next branch check covers the skipped changes. | [1](../tests/e2e/test_github_ci.py#L917), [2](../tests/e2e/test_github_ci.py#L939) |
| The check finishes with no open findings or review flags. | `PASS` | [Test](../research/ci-evolution/workflow/test_run.py#L621) |
| A test reproduces a previously unreported bug on the new code, whether or not it also fails on the old code. | `FAIL` | [Test](../research/ci-evolution/workflow/test_bug_records.py#L50) |
| Code review or TLC suggests a bug, but no test reproduces it in the program. | `WARNING` | [Test](../research/ci-evolution/workflow/test_bug_records.py#L97) |
| The same PR gets another push. The check no longer mentions the bug that failed the PR. | `FAIL` until the fix is verified or the bug is ignored. | [Test](../research/ci-evolution/workflow/test_bug_records.py#L543) |
| Only another unmerged PR reported the bug. This PR reproduces it too. | `FAIL`, even if both PRs have identical code. | [Test](../research/ci-evolution/workflow/test_bug_records.py#L68) |
| The target branch or a merged PR already reported the open bug. | `WARNING`, even if the latest check does not mention it. | [1](../research/ci-evolution/workflow/test_bug_records.py#L80), [2](../research/ci-evolution/workflow/test_bug_records.py#L559) |
| A different input triggers the same known bug. | `WARNING`. Keep both inputs to check the fix. | [1](../research/ci-evolution/workflow/test_bug_records.py#L119), [2](../research/ci-evolution/workflow/test_bug_records.py#L1141) |
| The update makes a reproduced bug much easier to trigger. | `FAIL`. Treat it as new. | [Test](../research/ci-evolution/workflow/test_bug_records.py#L108) |
| A test reproduces a bug, but it is unclear whether it matches a known bug. | `FAIL`. Treat it as new. | [Test](../research/ci-evolution/workflow/test_bug_records.py#L108) |
| Only one of two inputs that triggered a known bug now passes. | `WARNING`. The bug is still open. | [Test](../research/ci-evolution/workflow/test_bug_records.py#L838) |
| All recorded inputs pass on the same PR revision, or the affected feature was removed. | `PASS` once verified. | [1](../research/ci-evolution/workflow/test_bug_records.py#L865), [2](../research/ci-evolution/workflow/test_bug_records.py#L640) |
| A bug returns after a verified fix. | `FAIL`. Treat it as new. | [Test](../research/ci-evolution/workflow/test_bug_records.py#L80) |
| After a verified fix, the PR returns to the exact revision where the bug was reproduced. | `FAIL` even if the latest check does not mention it. | [Test](../research/ci-evolution/workflow/test_bug_records.py#L187) |
| A developer ignores the only finding. | `PASS` without rerunning the agent or TLC. Ignoring a bug is not a fix. | [Test](../research/ci-evolution/workflow/test_run.py#L379) |
| A later push to that PR does not reproduce the ignored bug. | `PASS` | [Test](../research/ci-evolution/workflow/test_feedback.py#L65) |
| A later push reproduces the ignored bug with the same or a different input. | `WARNING`. A regression, much easier trigger or uncertain match still fails. | [1](../research/ci-evolution/workflow/test_feedback.py#L65), [2](../research/ci-evolution/workflow/test_feedback.py#L94), [3](../research/ci-evolution/workflow/test_feedback.py#L112) |
| A different PR reproduces a bug ignored only on an unmerged PR. | `FAIL`. The other PR’s decision does not apply. | [Test](../research/ci-evolution/workflow/test_feedback.py#L337) |
| The exact reviewed code merges against the same target revision. | The ignore decision carries over to the target branch. | [Test](../research/ci-evolution/workflow/test_feedback.py#L157) |
| The merged code differs or the target moved. | Keep the findings, not the ignore decision. Check the merged code. | [Test](../research/ci-evolution/workflow/test_feedback.py#L187) |
| A developer tries to ignore a finding from an outdated check. | Reject the request. Leave the latest result unchanged. | [Test](../research/ci-evolution/workflow/test_feedback.py#L541) |
| A later push reproduces both the ignored bug and a different, previously unreported bug. | `FAIL` for the new bug. The ignored bug gets a warning. | [Test](../research/ci-evolution/workflow/test_feedback.py#L102) |
| The model cannot be parsed, or the run hits its cost limit with work left. | `INCOMPLETE` | [1](../research/ci-evolution/workflow/test_run.py#L509), [2](../research/ci-evolution/workflow/test_limit.py#L132) |
| No valid TLC check finishes and no bug would otherwise fail the check. | `INCOMPLETE`. Do not close earlier findings. | [Test](../research/ci-evolution/workflow/test_bug_records.py#L934) |
| The model parses and a real test reproduces a new bug, but TLC times out or an optional check fails. | `FAIL`. The reproduction still counts. | [1](../research/ci-evolution/workflow/test_run.py#L580), [2](../research/ci-evolution/workflow/test_run.py#L509) |
| Only an optional project check fails. | `WARNING` | [Test](../research/ci-evolution/workflow/test_run.py#L549) |
| A developer ignores the last bug, but a review flag or unfinished check remains. | Keep `WARNING` or `INCOMPLETE`, respectively. | [Test](../research/ci-evolution/workflow/test_feedback.py#L327) |
