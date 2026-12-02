# Brief coverage self-audit (spec-generation Phase 2.5)

Filled from the actual `spec/*.tla` and `spec/*.cfg` files. V0 neutrality: there are no
§6.1 model-checkable findings and the §6.2 ledger is empty, so the audit covers the scope,
the Scenarios and the §5 properties. Per-Scenario hunt configs are deliberately *not*
target campaigns; they are neutral coverage configurations (explicit mergers below).

## Scope items (`/work/scope.md`) → spec

| Scope item | Spec representation (base.tla) | Exercised by |
|---|---|---|
| exact-old election path | `ElectionTimeout`, `TriggerElect`, `Initialize`, `DoElect` (self VoteResponse + VReq fan-out) | all MC cfgs; traces (Elect tick/external, Initialize) |
| vote ordering | `VoteCmp`/`LeaderIdCmp`/`CLCmp` with `LeaderIdMode` adv/std | MC_* (adv), MC_std (std); traces (adv) |
| persistence abstraction | `vote`/`log`/`committed` persisted at the handler step; `Crash` keeps them, drops volatile state and responses to the dead incarnation; `StartupState` reloads | MC_crash, MC_crash2, MC_rich*, MC_norestore; traces (Startup/Shutdown, TestSetVote) |
| role transitions | `UpdateInternalServerState`, `BecomeLeader`, `BecomeFollowing`, `UpdateSS`, `RefreshServerState`, startup role | all; traces (state.server_state checked on every core event) |
| log-recency checks | `HandleVoteRequest` log branch; `HandleVoteResponse` reject path | MC (probe `ProbeNoLeaseReject` reached; log-reject reachable); not in traces |
| effective membership and joint quorum | `memb`, `MembAppend/Truncate/Commit`, `IsQuorum` over joint `cfgs`, `ChangeVoters`/`AddNodeCfg`, `MembFromLog` | MC_membership, MC_rich*, traces (ChangeMembership joint+uniform, retain learner) |
| protocol messages | `VReq`, `VResp`, `AEReq` (hb flag), `AEResp` (ok/conflict/higher) in a bag | all |
| crash/restart | `Crash`, `Restart` (leader restore on/off) | MC_crash, MC_crash2, MC_rich*, MC_norestore; traces |
| AppendEntries contact | `SendAppendEntries`, `SendHeartbeat`, `HandleAppendEntriesRequest`, `HandleAppendEntriesResponse`, `HandleLocalIO` | all; traces (ok path, stale sends after shutdown) |
| ordinary membership evolution | `ProposeMembership` (`ChangeMembership`, `AddLearner`), `RefreshServerState` | MC_membership, MC_rich*; traces |
| no progress claim without grounded fairness | no liveness property; no fairness in MCSpec | n/a |

## Scenarios (brief §2) → configs

| Scenario | Config(s) | Note |
|---|---|---|
| S1 vote ordering / persistence / grant | `MC.cfg` (reference), `MC_crash.cfg`, `MC_std.cfg` | merged into the reference + crash + std variant |
| S2 candidate lifecycle / establishment | `MC.cfg`, `MC_rich.cfg` (release), `MC_rich_dbg.cfg`, `MC_crash2.cfg` | external elect enabled in rich/crash2 |
| S3 membership / joint quorum | `MC_membership.cfg`, `MC_rich*.cfg` | learner add + joint + uniform |
| S4 AppendEntries contact | all cfgs (reactive, unbounded handlers) | heartbeat budget in rich/crash2 |
| S5 crash / restart | `MC_crash.cfg`, `MC_crash2.cfg`, `MC_rich*.cfg`, `MC_norestore.cfg` | leader restore on/off |

## Properties (brief §5) → definition / wiring / enabled

All MC cfgs (`MC.cfg`, `MC_crash.cfg`, `MC_crash2.cfg`, `MC_membership.cfg`, `MC_rich.cfg`,
`MC_rich_dbg.cfg`, `MC_std.cfg`, `MC_norestore.cfg`) enable the same 12 invariants and 2 action
properties (checked by `grep -c '^INVARIANT'` = 12, `'^PROPERTY'` = 2 for each); `Trace.cfg`
enables the same 12 invariants plus `TraceMatched`.

| Property | Defined in | Enabled in |
|---|---|---|
| TypeOK | base.tla | all MC cfgs, Trace.cfg |
| ElectionSafety | base.tla | all MC cfgs, Trace.cfg |
| LogMatching | base.tla | all MC cfgs, Trace.cfg |
| CommittedEntryPresent | base.tla | all MC cfgs, Trace.cfg |
| CommittedAgreement | base.tla | all MC cfgs, Trace.cfg |
| LeaderVoteIsOwn | base.tla | all MC cfgs, Trace.cfg |
| CandidateVoteIsOwn | base.tla | all MC cfgs, Trace.cfg |
| VoteNotBelowLeaderOrCandidate | base.tla | all MC cfgs, Trace.cfg |
| MembershipStateConsistent | base.tla | all MC cfgs, Trace.cfg |
| GrantedVoteResponsesFromCandidateVoters | base.tla | all MC cfgs, Trace.cfg |
| LeaderLastMatchesLog | base.tla | all MC cfgs, Trace.cfg |
| LeaderRoleHasLeaderObject | base.tla | all MC cfgs, Trace.cfg |
| VoteMonotonic (action) | MC.tla | all MC cfgs |
| CommittedMonotonic (action) | MC.tla | all MC cfgs |
| Liveness | none proposed (scope: no progress claim without grounded fairness) | — |

Each invariant is a falsifiable oracle in the model: the probe/mutation evidence and the
release-semantics run (`output/MC_rich_release_sim.log`, `MembershipStateConsistent`) show
the invariants can be made false by modeled transitions.

## Reachability / non-vacuity probes (`MC.tla` `Probe*`, run by `harness/run_probes.sh`)

Results are in `output/probes/` and summarized in `model-checking-report.md`.

## Coverage limits (honest gaps)

- Trace validation does not exercise: vote rejection (lease or log), rejected vote responses,
  AppendEntries conflict/higher-vote replies, HigherVote handling, heartbeats (all scope tests
  disable heartbeat), truncation. These paths are covered only by model checking.
- MC replication sender is restricted to `prev = matching`, full batch, one in-flight payload
  (code-derived for logs < 16 entries); base.tla keeps the general sender for traces.
- Leadership transfer, snapshots, purge, async log flush window: not modeled (brief §3.2).
