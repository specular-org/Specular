# Incremental modeling prototypes

Use the `ci-development` branch for these research prototypes. Start with the question you need to answer. Each entry links to the implementation, an evaluation procedure and the available results.

Start with [model maintenance](model-maintenance/), the flow behind `specular ci --workflow`. It checks a model against its code once. For every change, it then asks what the affected actions take for granted and what users rely on, settles the answers on the real code and with TLC, and reports the bugs.

| Question | Entry point | What to inspect |
|---|---|---|
| Which actions and stored facts does a code change affect? | [Scope V5](model-update/scope/) | A single update prompt with boundary checks and worked examples |
| How can a reviewer check an edit against a plan fixed in advance? | [Delta contract v5.3](model-update/delta-contract/) | Separate planning, editing, audit and repair prompts |
| Which facts about the code does the model depend on, and do they still hold? | [Assumption maintenance](assumption-maintenance/) | Notes kept above each action, and a worked OpenRaft example |
| Which guarantees should change? | [Invariant evolution](invariant-evolution/) | Acceptance criteria for the property update, plus earlier first-pass and clause-review skills |
| Does one model step match the code? | [Action testing](action-testing/) | Go and TLC adapters, paired observations and 13 model mutations |
| Do the checking configurations exercise changed actions with related properties enabled? | [Update coverage](update-coverage/) | Coverage matrix and configuration gaps |
| Can a recorded execution reach a useful starting state? | [Prefix branching](prefix-branch/) | Replay a prefix and explore alternative continuations |
| Can omitted actions affect an update property? | [Environment summary](env-update/) | Generate and check an `EnvUpdate` relation |

## Try a local check

From the repository root, run the following with Python 3 and Git. The first command checks the comparator. The second applies each mutation to a temporary copy of the archived V02 model and summarizes the recorded detections.

```sh
cd research/ci-evolution
python3 etcd-v0-v3/agent-runs/action-framework-final/out/framework/test_runner.py
python3 action-testing/mutation-evaluation/check.py
```

For a new update, start with the prior specification, the two source revisions and the intended abstraction boundary. Give each method a fresh copy. Keep reviewer notes, recorded results and comparison criteria outside the editing workspace. The examples below use different inputs and scoring rules. The full model-update corpus and some recorded traces are external to this branch.

## Earlier studies and storage

See [issue #188, section 3](https://github.com/specular-org/Specular/issues/188) for the research questions.

`etcd-v0-v3/` includes the experiment results: reports, per-run summaries and verdicts, comparison results, invariant decisions and scores, the bug-A reproduction, and TLC logs. Omitted: build caches, TLC state directories, per-test raw outputs (aggregated in each `comparison.json`), copied inputs and spec suites, input traces, and agent transcripts. TLC logs keep the statistics and the counterexample action sequence but not the per-state dumps; `events.json`/`summary.json` next to each log hold the condensed counterexample, and rerunning the command in `run.json`/`receipt.json` regenerates the full dump. `blind-incremental-bugs/` has no run outputs; its `blind-incremental-v0/` holds the V0 suites verbatim, since they are the prior input of `inv-e2e/`.

`inv-e2e/` keeps, per run, the exported model suite, harness, traces, reports, evidence, trimmed TLC logs, instrumentation diffs and a timeline of the session, plus the inputs of every run (`inv-e2e/README.md`, "Storage"). Full session logs and workspaces are archived outside git under `/proj/aiopslab-PG0/specula-ci/inv-e2e/`.

- `etcd-v0-v3/`: etcd/raft V0–V3 evolution experiment. Overview in `PLAN.md` and `REPORT-20260923.md` (Chinese).
  - 3.1 Action validation: `agent-runs/action-framework-final/`
  - 3.2 Invariant evolution: `agent-runs/inv-evidence/`, `agent-runs/inv-*/TASK.md`
    - Ablation of the judgment step with Claude Opus 5.5 (A0 product rules, A1 separating state, A2 executed evidence, A3 two-axis classification): `inv-ablation/`
    - The same judgment with a requirement-evidence ledger (`REQ-EVIDENCE` comments) in the input model: `inv-evidence-ledger/`
  - 3.3 Update-focused model checking: `experiments/campaign-prefix/`, `agent-runs/progress-probe-V03/`
    - Same-budget comparison of the bug B probe with ordinary model checking: `prefix-ablation/`
- `update-coverage/`: checks that the checking configs reach the update's affected actions with the suite's checks enabled (§3.3), with results on etcd V01–V03 and a MongoDB case study.
- `prefix-branch/`: branches from a recorded run into the update's affected actions instead of starting at Init (§3.3), with results on etcd V01–V03 from the 153-event prefix and from all 11 recordings of the V02 CI run, with each alarm checked against the previous version. `choose.py` ranks branch points.
- `env-update/`: finds the actions the focused update model leaves out, summarizes what they do as `EnvUpdate`, and checks the summary (§3.3), with results on etcd V01–V03 and a check of its action split on the 10 blind-study V0 suites.
- `inv-e2e/`: end-to-end blind test of the §3.2 invariant evidence in the full incremental workflow (v0 base skill, v1 divergence evidence, v2 plus the requirement-evidence ledger); epoch 1 is 7 cases × 3 arms, ungraded; its analysis of misses and invariant-evolution quality is in `inv-e2e/analysis/epoch-1/`.
- `blind-incremental-bugs/`: blind study of historical bug-introducing updates (§2.2): protocol, neutral cohort, runner tools.

Some archived scripts still use the original absolute paths.
