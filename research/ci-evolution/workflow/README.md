# Model updates and bug hunting for a PR

Update a model and its properties for one code change, then use them to find bugs. Each step is a fresh session with its own copy of the sources and the suite. Python prepares the workspaces, loads the selected skills and runs optional checks.

| Step | Default skills | Result |
|---|---|---|
| [Model](model.md) | [Action notes](../assumption-maintenance/action-notes/SKILL.md), [scope](skills/update-scope.md), [assumptions](../assumption-maintenance/review-assumptions/SKILL.md) | A revised `spec/` with its action notes refreshed |
| [Action testing](actions.md) | [Faithfulness](skills/spec-code-faithfulness.md) | The model repaired where it differs from the code |
| [Properties and model checking](properties-and-checking.md) | [Property update](../invariant-evolution/property-update/SKILL.md), [TLC Watch](watch/README.md) | Properties that fit the new code, checked with TLC, plus model repairs with evidence |
| [Bugs](bugs.md) | [Bug origin](skills/bug-origin.md) | One list of the bugs that all steps found, in `bugs.md` |

Every step may build and run the code, write tests and run TLC. No step may change a guard, a bound or a property just to make a check pass. A step receives the suite of the step before it, whose action notes carry its assumptions, but not its report or conversation. Only the last step also gets the earlier reports, so that it looks for new bugs and can collect all of them. The runner fails a turn that changes `old-spec/`, `model-scope.md` or `update.patch`. The workspaces share a host and do not provide read isolation.

## Before the first update

Add [action notes](../assumption-maintenance/action-notes/) to the model once. They record which code each action models and which simplifications and assumptions it depends on. The model step rechecks them on every update. Without them the workflow still runs, and the model step adds notes only to the operators it touches.

## Start

Use Python 3.10+ and a signed-in Codex CLI supporting `exec --json` and `exec resume`. Run from `research/ci-evolution/workflow`. Use a self-contained case directory without symlinks.

```text
case/
  old-source/
  new-source/
  spec/base.tla      plus any wrappers and configurations
  model-scope.md
  update.patch       optional; `git show` output names the new commit for the notes
```

```sh
export TLA2TOOLS=/path/to/tla2tools.jar
python3 run.py start /path/to/case /path/to/new-run
```

Choose a fresh output directory outside the case. Add `--model NAME` to select the LLM for all steps. Use `--effort LEVEL` to set Codex's reasoning effort, including on resume and repair. Omit it or use `--effort default` to let Codex choose.

`TLA2TOOLS` needs an absolute path. Set `TLC_COMMUNITY_MODULES` if a suite needs the extra modules.

For TLC review, put `java`, `javac` and `jar` from the same JDK (21 or later) on `PATH`. The workflow builds the observer before the first agent turn. If the build fails, fix the setup and use `resume`. If you switch to an incompatible JDK during an interrupted TLC review, restore the original JDK or use `resume --fresh-context` to restart that step.

To run every step with Claude Code instead, add `--agent claude-code`. Each turn then goes through Specular's adapter, `scripts/launch/adapters/claude-code.sh`. The run directory keeps the prompt of each turn in `NN-role.prompt.md`, its log, final answer and usage in `NN-role.log`, `NN-role.last-message.txt` and `NN-role.usage.json`, and the session in `role.resume.json` for the model and property steps, which `repair` resumes, or in `NN-role.resume.json` for the others. `--effort` sets the reasoning effort, `high` by default. `--claude-alias NAME` uses the Claude configuration in `~/.NAME`, so that your own settings, hooks and plugins stay out of the run. Claude Code still reads `.claude/` and `CLAUDE.md` in the folders above the run directory, so choose one outside your projects. Unlike Codex, this path does not limit writes to the workspace. A failed adapter call fails the run.

Read **`bugs.md`** in the run directory first. For each bug it says what goes wrong, where, whether this update brought it in, and whether the evidence is a run of the real code, a TLC trace or reading. The updated suite is in **`properties/spec/`**. For the next update, copy that suite into the next input case. Review notes with an `open` line first. The ones that ask for a comparison with the code are leads for [action testing](../action-testing/).

The run directory also holds the exact prompts, session IDs, command events and check logs. Keep it private. Exit 0 means the workflow completed. It makes no claim of model equivalence. Exit 2 on a completed run with `needs_review` indicates a listed bug, a failed check or a finding of the TLC review. Inspect `run.json` and the corresponding log. Exit 3 means that the run is `incomplete` because of its [cost limit](#cost-limit).

## What did this update break?

Only the final bug step reports [bug origins](skills/bug-origin.md). In the default workflow, it reviews earlier findings alongside its own and counts each root cause once in `bugs.md`, even if several properties failed.

| Origin | What the comparison of the two code revisions showed |
|---|---|
| `INTRODUCED` | The update added the defect, for example by passing an input that violates a function's contract. |
| `NEWLY_EXPOSED` | The defect already existed, but the update opened the first path to it. |
| `PRE_EXISTING` | The failure was already possible, even if the update made it more likely. |
| `UNKNOWN` | There was not enough evidence to tell. |

For example, if a more detailed model reveals a race that both code revisions allow, the race is `PRE_EXISTING`. Check the reason on each finding: the agent can infer the origin from source code without running both versions. The labels do not change the review status or exit code.

## Save findings for CI

For a PR, give the default workflow a private history directory per repository and target branch:

```sh
python3 run.py start case run-17 --ci-dir /data/my-project/main \
  --base "$OLD" --revision "$NEW" --pr 17 --pr-base "$TARGET"
```

Use consistent, immutable IDs for the old source, new source and actual PR target. Omit both PR flags for a branch update. The caller must serialize checks for the same target branch and reject stale events. Only the latest run for each PR or branch can be checked or repaired again. Without these flags, the workflow still produces its usual Markdown report.

In such a run, the workflow removes binary files over 100 KB, such as TLC states and build output, from the folder of each finished step and compresses logs and traces over 100 KB. `specular ci` also removes the source copies of a finished run, which can then no longer be checked or repaired again.

`specular ci --workflow` is such a caller. It keeps the history in `update-workflow/bug-history` in its CI directory and passes Git tree IDs: the tree of the current model's source as `--base`, of the checked source as `--revision`, and of the target branch revision that the PR was merged into as `--pr-base`. The target can be ahead of the model, when the branch has commits the model has not checked; the check then covers them too. It checks a PR as a local merge. A push event does not say which PR it merged, so the workflow file looks it up first (`specular ci --find-merged-pr`) and passes its number. A PR reuses only the result of its own latest check. Before it reuses a PR result after the merge, it runs `record-merge`; unless that prints `reusable`, it checks the merged code. If it cannot reuse the PR result, because the target moved before the merge or the check configuration changed, it runs `record-merge` with `--pr-revision` and checks the merged code. Without the PR number, it finds the PR check by the merged tree ID, which matches only if the target did not move. It does not run a merge queue group that matches no checked PR, since a group has no single PR.

Read [`ci-bugs.json`](ci-bugs.schema.json) from the finished run. Verify the run, PR and revision IDs. The exit code signals whether the workflow needs review; it is not the verdict.

- `FAIL`: a real test reproduced a previously unreported bug. This includes a bug that already existed in the old code. Pushing to the same PR does not clear a failure.
- `WARNING`: only previously reported bugs or unverified findings remain, or a check needs review.
- `PASS`: no unresolved findings or review flags.
- `INCOMPLETE`: the run did not finish or the model failed to parse. Treat missing or invalid results as incomplete too. A TLC timeout cannot clear a finding or hide a reproduced regression.

The final agent reports once. Python renders `bugs.md` and saves the evidence separately from the model in `bugs.sqlite3`. In `ci-bugs.json`, `reported_before` distinguishes a known bug from an unverified first report, which can both produce warnings. The `origin` label explains where the bug came from. It does not decide the verdict.

Use the bug key to recognize a bug reported on the target branch, reported by a merged PR or ignored on this PR. A different input for the same open bug does not by itself fail the check. An uncertain match, a much easier trigger or a recurrence after a confirmed fix counts as new.

Use inputs to verify a fix. For example, if both `handle(1,0)` and `handle(2,0)` crash, fixing only the first does not close the bug. On a PR, confirm all failing inputs on the same revision, using the recorded input names. A matching pass or verified feature removal counts. Silence does not. Checking the old code is optional: one passing test there does not establish that a previously reported bug was fixed.

Unmerged PR reports stay private to that PR, even for identical code. When reusing a PR check, the trusted caller must verify the merge and record it before the next check:

```sh
python3 run.py record-merge --ci-dir /data/my-project/main \
  --pr 17 --base "$TARGET" --revision "$NEW"
```

This command trusts the caller to verify the merge. It does not query GitHub or run an agent. Use the same kind of source IDs as in the check (for example, Git tree IDs). If the checked base and source still match, the branch can reuse the latest complete PR result.

If the merged tree differs from the checked PR, identify both. Use the original checked base even if the target advanced through unchecked commits:

```sh
python3 run.py record-merge --ci-dir /data/my-project/main \
  --pr 17 --base "$CHECKED_BASE" --revision "$MERGED" --pr-revision "$CHECKED_PR"
```

If the branch advanced, its latest check was incomplete, or the merged tree differs, `record-merge` keeps the PR's findings but does not apply its fixes, and prints `check the merged code` instead of `reusable`. Run a branch check on the merged code. An incomplete branch check does not stop the reuse when its revision was the PR's target and the PR check started from the branch's last checked revision, since the PR check covered it. The PR check itself must be complete and match the head that was merged.

Keep pre-change prototype journals for reference and start a fresh history: those journals mixed unmerged findings with branch reports.

### Compare a failure with the PR target (experimental)

Add `--attribution` to the CI `start` command above. It asks the existing bug step for [short observations](attribution.md) per reproduced input. It uses extra tokens, not another agent turn. After the check, run:

```sh
python3 run.py attribute run-17
python3 run.py attribute run-17 --repo /data/project --replay /opt/ci/probe --budget-seconds 30
```

The command prints private JSON. It reads only current, visible reproductions from the latest finished check. It does not change the verdict, origin, reports or history. Without options it only compares observations. The model's old source can be older than the actual PR target. In that case the old test is not evidence about the target. Branch checks use the old source as the target.

- `same` means the same symptom occurred, not necessarily for the same reason. `passed` means the target reached the trigger and met the expectation for this input.
- `missed` means the trigger did not happen. `nearby` means a different input on the same build showed the symptom. Neither rules out a new problem in the PR.
- `different`, `absent`, `unavailable` and `unknown` distinguish another failure, a missing feature, a test that could not run, and insufficient evidence.

With `--repo`, use full commit IDs from a trusted local Git repository. Specular looks at the reported file in up to 50 first-parent changes and suggests at most three commits. These are leads, not proof. An empty list can also mean missing history or an exceeded limit.

The optional helpers are trusted executables, not commands from the report. Use absolute paths outside the run and repository. Helpers inherit your environment and are **not sandboxed**. Treat their input as untrusted data. Map known test names to safe, isolated tests; never execute a supplied string. Git and helpers share a time budget (default 30 seconds). Set any spending limit in the helper itself.

- `--replay` runs only for inconclusive comparisons (`unknown`, `missed`, `unavailable`) with a witness. The helper reads one JSON object on stdin with `kind: "replay"`, run and check IDs, `base`, `target`, `revision`, `key`, `input`, `witness` and `nearby`. It writes one JSON object (at most 64 KiB) to stdout. Echo `target`, `key`, `input` and the witness's `context`, `trigger`, `expected`. Report `build`, `actual`, `reached` and `outcome`. Use `true` for same, passed or different; `false` for missed; `null` for unknown. For absent or unavailable omit the observation and build. After a miss, one more request sets `nearby: true` and includes the build. Return a different input on that build. Only Specular can assign `nearby`.
- `--investigate /opt/ci/reviewer` optionally requests advice for at most one unresolved input after replay and Git. It receives `kind: "investigate"`, the comparison, title and detail. Return `{"note":"..."}`. The note cannot change the comparison. Keep text fields to 1,024 characters each. Do not include secrets.

### Ignore a finding

Use the bug ID in `bugs.md` or `ci-bugs.json` from the latest finished check. For example:

```sh
python3 run.py ignore /path/to/run BUG-7ce9ea1112f604ac \
  --actor alice --reason "The retry uses the same request ID. The server ignores duplicates."
```

This updates `bugs.md`, `ci-bugs.json` and the run status without calling an agent or TLC. The journal keeps the original result, the bug ID, the code revision, who made the decision, when and why. Other findings, review warnings and incomplete checks still count. If saving the result was interrupted, repeat the same command.

The decision covers the reviewed inputs for that bug. On a PR, it also holds on later pushes and when the target moves, until the PR or the branch verifies a fix for that bug. Ignoring it on a PR does not change other PRs or the target branch. Only a verified merge of the exact checked tree against the same target carries the decision to the branch. If the target moved or the merged code differs, the branch check still has to account for the PR's findings.

Ignoring a bug is not proof of a fix. If a later push to the same PR reproduces it, even with a different input, the finding returns as a warning. For example, ignoring `handle(1,0)` does not hide a later crash at `handle(2,0)`. The check still fails if the bug was fixed and returned, is now much easier to trigger, or the match is uncertain.

This is a local command, not a GitHub comment handler. A trusted caller must check write access, supply the authenticated actor and verify the current PR head and target. Serialize the entire command, including retries, with checks, repairs and merge recording for that branch.

For delayed requests, pass `--attempt` with the `ci.attempt` value from `run.json` **at review time**. This rejects feedback after a recheck, even if it used the same directory and bug ID. Older reports can omit inputs. Recheck those runs before dismissing a bug with multiple inputs.

## Read the check, or run it again

Read the latest `checking-NN/report.md`, `.runs/evidence.csv` and `.runs/report.json` inside the indicated directory. To check a finished run again, use the following command. The bug step follows if the config has one.

```sh
python3 run.py check /path/to/existing-run
```

Each check starts from a copy of `properties/spec/` with the old model and source snapshots. Its fixes go back into `properties/spec/`, with the diff in `NN-checking.diff`. Earlier reports and conversations stay outside that workspace.

The run returns `needs_review` when the final suite does not parse, or when the report flags an issue, a declared scenario lacks joint evidence, required state invariants lack measured returns, or a watched or supplied property fails. Scope, replay and temporal obligations remain subject to review. A completed check describes the explored scope only.

## Cost

The runner prints the estimated cost of the run at the end. `run.json` holds the total under `cost`, and the start, time, tokens and cost of every turn under `usage`, including failed turns and repairs. The time is missing if the runner itself was killed.

- Codex reports no cost. The runner prices each request in the session files under `CODEX_HOME`, including those of subagents, at [OpenAI list prices](../../../docs/agents/codex.md#pricing-updates). It assumes the default lifetime for cache writes.
- With `--agent claude-code`, the runner takes the estimate of Claude Code from the adapter's usage file. For a stopped turn, it reads what Claude Code saved in the session.

A total marked `incomplete` leaves something out or is uncertain. This happens when a turn was stopped or failed, when a model has no known price, or when a run has turns from before the cost was recorded.

### Cost limit

Add `--cost-limit USD` to stop a run when it has cost that much. There is no limit by default.

```sh
python3 run.py start /path/to/case /path/to/new-run --cost-limit 20
python3 run.py resume /path/to/new-run --cost-limit 30
```

A run that reaches its limit ends as `incomplete`, keeps its work and prints the command to continue. Raise the limit with `resume`, as in the second command above, or remove it with `--cost-limit none`. The limit covers everything the run directory has cost, including earlier turns, `check` and `repair`. It stays in place until it is changed.

- With Codex, the runner checks the cost every few seconds and stops the step, so the final cost can be a little higher than the limit.
- With `--agent claude-code`, the runner checks the limit before each step. A step that has started is finished, so the final cost can be higher by up to one step. The budget option of Claude Code is not used, because it tells the model how much is left, and the model then skips checks to save money.
- The limit uses the same estimates as above. It cannot count a Claude Code turn that was killed before it saved its cost. If the price of a model is unknown, the run stops as `incomplete`.
- If the last agent step just reaches the limit but finishes, the run completes as usual.

### Statistics

Summarize the runs, time, cost and bugs of a period:

```sh
python3 stats.py /path/to/runs --since 2026-12-01 --until 2026-12-31
```

Give it runs or folders that contain runs at any depth. Both days are included, in the time zone of the machine. Without them, all runs count.

Each turn counts on the day it started, so a run that was resumed, checked or repaired later can belong to several periods. The time is the time of the agent turns. The status is the current one of the run. Totals are marked `incomplete` as above, or when the time of a turn is missing. Turns from before the start was recorded are left out of a period, and the command says how many.

The bugs come from runs with [`--ci-dir`](#save-findings-for-ci). A bug found is one that a test reproduced. Findings that no test reproduced are counted separately. The cost per bug is the cost of all runs in the period, also of those without a bug, divided by the bugs found.

- Each bug counts once per `--ci-dir`, on the day of the turn that first reproduced it. Later reports do not count again, not even when the bug returns after a fix.
- An ignored bug still counts, but the output says how many were ignored, for example `Bugs found: 5 (1 ignored)`. It stays marked if a later check reports it again. If a finding was ignored before a test first reproduced it, the bug is not marked.
- A bug that was already known at its first report in the given folders is left out, because an earlier run found it.
- If some runs have no bug records, the bugs and the cost per bug are marked `incomplete`. If none has them, the bugs are `unknown`.

## Resume

A run can stop early, for example after Ctrl-C, a crash, a usage limit, a cost limit or a failed step. Continue it on the same machine and account:

```sh
python3 run.py resume /path/to/new-run
```

Ctrl-C marks the run as `interrupted` in `run.json` and prints this command. After a harder kill, `run.json` still says `running`, and `resume` works all the same.

Finished steps are not run again. The interrupted step continues in its own session and workspace, as a new turn. The model and the other settings stay those of the run. This also works for an interrupted `check` or `repair`.

The interrupted step starts over in a new session and a fresh workspace if its session was not saved or if its inputs were changed. Use `--fresh-context` to start it over yourself, for example when the session fails again and again. The old workspace stays in the run directory: as `NN-role.interrupted/` for the model and property steps, and under its own name for the others. `NN-role.before/` holds the suite that a step started with.

If a step finishes but its result cannot be used, for example because the bug report has text before the JSON, the runner tells the agent why and continues the step once by itself, as a new turn. The run stops if that result is rejected too, or if the session was not saved. `resume` then continues it as usual.

`resume` refuses while the run or its agent is still working, because an agent can outlive a killed runner. A TLC call that was killed counts as incomplete, so the TLC review can then end with `needs_review`.

## Review the changes

Each turn that edits the suite leaves a diff such as `01-model.diff` or `03-checking.diff`. The report of the same turn explains the changes. After an interruption, the diff of the resumed turn covers the whole step. The suite of the model step stays in `model/spec/`.

## Swap components

The config names the steps that run. Remove the entry of a step to leave it out. In the default config, `checking` holds the property update as well.

- [separate-properties.json](separate-properties.json) updates the [properties](properties.md) in a session of their own and ends with a [TLC review](checking.md).
- [three-steps.json](three-steps.json) updates the [model and its properties](update.md) in one session, tests the actions, and ends with a [review](review.md) that questions the properties and searches with TLC.

Add `"bugs": ["skills/bug-origin.md"]` to either configuration to look for bugs at the end and report their origins. Use `"bugs": []` for bug hunting without the origin counts. A config without `checking` runs without TLC review and does not need `TLA2TOOLS`. `--round3` adds the review to such a run.

Copy [default.json](default.json) beside it and pass `--config experiment.json`. Replace a skill path to try a different method, or remove it to disable that guidance. `prompts` replaces the instructions of a step by another file of this directory. Paths are relative to the configuration file. An empty list keeps the role instructions alone. The skills in `skills/` are versions of the research skills without their limits on scope and checking.

To add a tool, put an argument list under `checks`. For example, on a suite that defines `AffectedActions` and has checking configurations, use this entry for [update coverage](../update-coverage/).

```json
{
  "coverage": ["python3", "{research}/update-coverage/check.py", "{spec}",
               "--seconds", "10", "--retry-seconds", "0", "--out", "{out}"]
}
```

Use a trusted configuration. Each command runs directly in the final spec directory. The runner expands `{research}` to this research tree, `{spec}` to the candidate directory and `{out}` to a fresh path for the tool. A nonzero exit requests review. Inspect the report for coverage gaps even when the command succeeds.

## Repair

Use the original machine and account. Supply the specific evidence.

```sh
python3 run.py repair /path/to/new-run model "The current state merges two request identities. Separate them."
```

A model repair resumes the model step, archives the previous candidate in `previous-spec-*/` and runs the later steps again on the revised model. With a separate property step, `repair RUN properties "..."` resumes only that step and the ones after it. In the default flow, `check` repeats the property step in a fresh session. Feedback is manual so a counterexample can be investigated before a property changes.

Run `python3 -m unittest` for offline tests. Set `TLA2TOOLS` to include real TLC integration tests. Project-specific action and trace adapters and automatic routing of counterexamples remain TODOs. The [contract experiment](../model-update/delta-contract/) uses a separate multi-step protocol.
