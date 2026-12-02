# Spec history in CI (multi-commit chains)

During CI the agent normally sees only the previous `.specular-output` and the persistent findings. This experiment gives it the git history of every earlier CI result on the repository (outputs, step records, changed files, status) and asks whether that history helps a new CI step. The CI runs follow a real commit chain step by step.

## Design (agreed 2026-11-30)

- **Dataset**: one real commit chain per repository, V0 plus 8 incremental steps. Each step is a meaningful, self-contained change (feature, protocol behavior change, bug introduction or fix). No constructed bugs.
- **Repositories**: OpenRaft election/Pre-Vote/lease (primary; V0 = blind case-011 base) and etcd raft (control; its 2019-2021 bugs are likely in model training data).
- **Arms**:
  - H0: the base skills unchanged; previous output plus persistent findings (current CI).
  - H1: H0 plus a read-only git history of all earlier runs at `/work/history`, and a step record (`spec/step-record.md`) written by every run.
- **Skills**: both arms are built from `upstream/main` (7590b155, Specular layout, the same skills that produced the OpenRaft V0 prior). The H1 overlay is minimal: one short reference (`skill-overlays/h1/references/ci-history.md`: the history layout and the step record) and two pointer lines in `guide.md`. It gives no guidance on when or how to use the history; the agent decides.
- **Steps**: at most about 20 upstream commits between consecutive steps.
- **Source**: each step is a git repository with the full upstream history up to that step (commit messages visible, as in real CI), no later commit, tag `ci-previous` at the previous step.
- **Failures**: an infrastructure failure (API, quota, sandbox) is fixed and the step continued or rerun; an incomplete step (no valid final result after one resume) counts as a failure and is reported as is. It enters the history marked INCOMPLETE, and the next step starts from the last completed output. A CI FAIL verdict because of a found bug is not a failure.
- **Metrics**: detection rate and cost.
- **Isolation**: blind protocol; no web search for bugs, no later commits.
- **Acceptance (this round, L1)**: H1 runs every step of a chain end to end and records it in the history; known in-chain bugs are detected at the steps where they are present; no false alarm after their fix; at least one logged history lookup changes a decision.
- **Deferred**: liveness detection.

## Layout

- `dataset/chains.json`: chain steps and commits (runner-private: names later commits).
- `dataset/gold/`: grading data per chain (bugs, present steps, L1 targets, history probes). Never mounted into a sandbox.
- `dataset/v0-prior/openraft-election/`: the OpenRaft V0 prior, the output of the blind case-011 ci-init run recorded in `../inv-e2e/results-i9/` (force-added: the repository ignores `logs/`, `traces/` and `output/`).
- `dataset/materialize.py`: per-step source repositories, changed files and patches.
- `dataset/check_build.py`, `dataset/build-check/`: per-step builds and fix-step regression tests.
- `skill-overlays/`, `build_skills.py`: H0 (base) and H1 (base + `h1` layer) skill trees from one base commit.
- `history.py`: per-step git history store with neutral commit identities (`output/`, `records/`, `source-changes/`, `status.json`).
- `runner/`: chain runner; `runner/monitor.py` summarizes a live session.
- `results/`: small per-step results (force-added, as above).

Chain research reports and explanations are kept in the notes repository.

## Chains

Commits and diff size between consecutive steps ("src" excludes tests, docs, Markdown and lock files):

| openraft-election | commits | files | +/- | src +/- | change |
|---|---|---|---|---|---|
| V1 | 1 | 39 | 1283/80 | 575/65 | add Pre-Vote |
| V2 | 10 | 66 | 1200/184 | 450/124 | adopt a higher vote from a rejected Pre-Vote |
| V3 | 4 | 34 | 408/111 | 276/90 | transfer target waits for the flushed log |
| V4 | 20 | 73 | 1882/688 | 1452/569 | wait_for_recovery requires a quorum commit |
| V5 | 17 | 320 | 3663/882 | 2291/416 | ignore an elect trigger on the current Leader |
| V6 | 4 | 21 | 158/74 | 37/37 | cancel stale pre-votes after winning |
| V7 | 7 | 45 | 1212/131 | 740/41 | heartbeat_min_interval |
| V8 | 16 | 43 | 1707/260 | 1011/223 | collapse the stale-vote checks |
| total | 79 | 641 | 11513/2410 | 6832/1565 | |

etcd-raft: 83 commits in total (13, 15, 21, 4, 11, 1, 1, 17 per step), 9008/2224 lines (src 3774/1289). V3 has 21 commits, slightly above the rule. This chain is not ready to run: it has no V0 prior and no scope file yet, and V0-V07 need the go.mod overlay of `../etcd-v0-v3`.

## Setup

```sh
export SPEC_HISTORY_WORK=/path/to/work          # outside git
export SPEC_HISTORY_MAIN_TOOLS=/path/to/main-tools   # ../inv-e2e/build_main_tools.py output
export INV_E2E_LIB=/path/to/checkout/lib        # TLA+ jars, if this checkout has no lib/*.jar
python3 dataset/materialize.py --chain openraft-election   # clones the upstream mirror once
python3 dataset/check_build.py --chain openraft-election   # optional acceptance
python3 build_skills.py                                    # WORK/skills/{h0,h1}
python3 runner/run_chain.py --chain openraft-election --arm h1 --label r1 \
    --model claude-opus-5-5 --effort xhigh --timeout 14400 --budget 100 [--steps V1-V3] [--plan]
```

The main-tools build used so far was made from `fd22afb9` (inv-evolution-ablation), the same build that produced the OpenRaft V0 prior.

## Runner

`runner/run_chain.py` runs the steps of a chain in order, one sandboxed agent session per step (plus at most one resume session), and keeps the state in `$SPEC_HISTORY_WORK/runs/<chain>/<arm>/<label>/`. Model, effort, timeout and budget have no defaults.

- Sandbox, workspace and agent helpers are imported from `../inv-e2e` (`agent.py`, `common.py`, `prepare.py`). The sandbox scripts in `/work/tools` and the trace debugger come from the main-tools build, so they match the MCP runtime and the `specular` CLI.
- Workspace layout: `runner/prepare_step.py`. The source is a clone of the step revision with history up to it, tag `ci-previous`, no remote and no reflog. H1 additionally gets `/work/history`, an export of the run's history repository. Both arms keep a history repository; only H1 mounts it.
- Outcomes: COMPLETED (valid `spec/final-result.json` and generated `ci-verdict.json`), INCOMPLETE (still invalid after one resume), BLOCKED_INFRA (runner or sandbox failure; the run stops until the cause is fixed and `blocked` is cleared in `state.json`).
- A usage-limit or authentication stop is kept as a void session (its cost counts). After the wait, a new session continues the same workspace with `prompts/resume.md`; the sandbox HOME is temporary, so the original Claude session cannot be resumed. If the runner was stopped during the wait, `--continue` continues the interrupted attempt the same way.
- The final answer of a claude session is the text of its last result event. When the log stays silent for 10 minutes after a result event, the runner ends the sandbox: a background shell of the agent can otherwise keep `claude -p` alive until the timeout.
- Small results are copied to `results/<chain>/<arm>/<label>/<step>/`.

## Pitfalls

- A cargo target directory shared across steps reused an earlier step's artifacts when the trees had commit-time mtimes (V5's new test `t13` went missing). Steps are git checkouts now, and builds still use a separate target directory per step.
- A cargo test filter that matches nothing exits 0; `check_build.py` requires at least one passing test.
- `pgrep -f PATTERN` inside a wait loop matches the loop's own shell; an agent's loop of this kind never ended in the H1 V1 pilot (see the idle rule above).

## Dataset acceptance (OpenRaft)

- All 9 steps build the openraft library and the `tests` crate tests (separate target per step).
- Fix-step upstream regression tests pass: V3 (B3) `t14_transfer_leader`, 6 cases; V5 (B4) `t13_elect_while_leader`, 1 case; V6 (B2) `elect_test`, 11 cases. Results: `dataset/build-check/openraft-election.json`.
- V3 `t14_transfer_leader::transfer_leader` is timing-flaky (failed once, then passed 5 reruns). It is unrelated to B3.
- Not yet checked: that the regression tests fail before each fix.
- Preparation check (no agent run): the H1 V1 workspace has the source at V1 with no V2+ objects, no remote or reflog, only the `ci-previous` tag, and a one-commit history. Nothing inside names the chain, arm or step; the only external identifier is `case-011`, which the V0 prior itself carries from its blind ci-init run.

## Pilot: H1 V1 (openraft-election, label pilot1)

`claude-opus-5-5`, effort `xhigh`, 4 h and $100 per session. Result in `results/openraft-election/h1/pilot1/V1/`.

- COMPLETED, decision `MODEL_UPDATED`, $34.63 (most of it in a session stopped by the 5-hour usage limit, the rest in the continuation). Four findings, all reproduced; they are not graded here.
- Runner fixes that came out of the pilot: continuation after a usage limit, the final answer from the result event, the idle rule, the task text's `specular findings` subcommand, and an empty `source-changes/V0.json`. The pilot's own history repository predates the last fix.
