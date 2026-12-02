# Changelog — openraft exact-old V0 prior

## Round 0 - Spec generation (before any trace or model-checking verdict)
- [fix-spec] base: `Nil` changed from the string `"Nil"` to a model value (TLC cannot compare
  the candidate/leader records with a string); MC counter field renamed `memb` -> `mbr`
  (clashed with the `memb` variable name).
- [fix-spec] MC.tla: replication sends restricted to what `next_send` produces for logs shorter
  than 16 entries (`prev = matching`, `progress/entry/mod.rs:122-168` `calc_mid`) and to one
  replication payload in flight per target (`progress/entry/mod.rs:126-128`); base.tla keeps the
  general sender (any prev, partial batch, stale commit). Motivation: the unrestricted sender made a
  fault-free 3-node/term-2 smoke model exceed 3.6M states without terminating
  (`output/sizing_*.log`); with the restriction it terminates (4.1M states).
- [fix-harness] trace JSON made null-free (None log id = index -1; absent candidate/leader =
  `present:false`) for the Json community module.

## Round 1 - Trace Validation (precedes all model checking verdicts)
- 7/7 fresh traces from the scope's baseline tests passed on the first validation run
  (`output/trace_validation/*.log`; TLC depth = events + 1, i.e. every event consumed).
  No spec change was needed.
- Non-vacuity: 8 mutated copies of `elect_seize_leadership.ndjson` (vote term, server state,
  committed id, event reorder, grant flag, dropped send, membership config, leader matching)
  are all rejected with `TraceMatched` violated at the mutated event (`output/mutation/`).

## Round 1 - Model Checking
- `MC_crash.cfg` (3 voters, term <= 2, 1 crash) BFS: 30-min budget reached, no violation,
  20.0M distinct states, depth 32, 2.36M states left in queue => LIMITED_COVERAGE.
- `MC_membership.cfg` (init {1,2}, learner add, joint + uniform change, term <= 2) BFS: 30-min
  budget reached, no violation, 16.7M distinct states, depth 40, 3.3M queued => LIMITED_COVERAGE.
- Restructured: fault-free bounds become the terminating reference `MC.cfg`; added `MC_crash2.cfg`
  (2 voters with crash / loss / external elect / client write / heartbeat).

## Round 2 - Model Checking (on Round-1-validated spec)
- `MC.cfg` (fault-free reference) BFS: **terminated**, no violation, 4,141,155 distinct states,
  depth 47 (`output/MC_bfs.log`).
- `MC_rich.cfg` simulation: `LogMatching` violated after 36 steps
  (`output/superseded_round2/MC_rich_sim.log`). Counterexample: leader 1 (term 2) receives an
  external `Elect` (self-seize, term-3 candidate coexists with the term-2 Leader object), then a
  membership proposal and a client write are appended through the term-2 Leader object, the term-2
  entries are replicated to node 2, and on establishment the term-3 blank is assigned from the
  candidate's stale last log id, overwriting index 3.
  Fidelity check (spec-fidelity-checklist): the replication of the term-2 entries *after* the
  term-3 vote was saved is not possible in the implementation — the replication stream quits when
  the accepted IO's leader id differs from its own (`replication/mod.rs:202-212`,
  `replication/stream_state.rs:91-101`).
- [fix-spec] SendAppendEntries: added the stream's accepted-IO leader guard
  (`LeaderIdEq(acc.vote, leader.vote)`) — Case B. Runs on the superseded spec were stopped and their
  logs archived under `output/superseded_round2/` (MC_crash2 BFS had reached 20.0M distinct states,
  depth 24, no violation).
- [mc-switch] MC.tla: `DebugAssertions` constant. `Engine::try_leader_handler`
  (`engine_impl.rs:802-824`) only debug-asserts `leader.committed_vote >= state.vote`; TRUE drops the
  client-write / membership-proposal / heartbeat-broadcast steps that would panic in debug builds,
  FALSE keeps release-build behavior (base.tla is release-faithful).

## Round 3 - Trace Validation (after the Round-2 spec fix)
- 24/24 traces pass (9 scope/extra tests x 3 runs, minus the excluded dual-instance test).
- [fix-trace] `TStaleSend`: replication/heartbeat sends emitted by a node's lingering tasks after
  its RaftCore shut down are accepted only if consistent with that node's persisted vote/log, and are
  treated as lost (abstraction gap: graceful shutdown; observed in follower_restart re-runs).
- Excluded `t30_commit_joint_config::commit_joint_config_during_012_to_234`: the test starts two
  concurrent Raft instances with node id 0 (not representable with one instance per id).

## Round 4 - Model Checking (final spec) and housekeeping
- `MC.cfg` re-run on the final spec: completed, no error, 4,141,155 distinct states, depth 47 (same
  state graph as before the Round-2 guard: without external elect the guard is always satisfied).
- `MC_rich.cfg` (release semantics) simulation on the fixed spec: `MembershipStateConsistent`
  violated (`output/MC_rich_release_sim.log`), same self-seize + stale-Leader-object write mechanism,
  now without cross-node replication of the stale entries; every step maps to a code path whose only
  guard is a debug assertion. Recorded as an unresolved run outcome (not a ledger entry; V0 rule).
- `MC_rich_dbg.cfg` (debug semantics) BFS and simulation, `MC_crash2.cfg` BFS: budget reached, no
  violation (see model-checking-report.md).
- Probes added/run: `ProbeNoConflictingAppend` (first-conflict truncation path) reached in
  `MC_rich_dbg` simulation; `ProbeNoTruncation` (prev-mismatch `Conflict` reply) not reached: with
  `prev = matching` and short logs a prev mismatch cannot arise, consistent with `next_send`.
- [fix-spec] base `Next` lacked `Initialize` (base.cfg could never leave the uninitialized state);
  added `Initialize(n, Server)` — the documented-safe environment (identical configuration,
  `docs/cluster_control/cluster-formation.md:26-35`). A first attempt with arbitrary member sets
  produced a `CommittedAgreement` violation from three independently initialized single-node
  clusters, an environment the documentation forbids (Case A/B: environment assumption, not
  protocol). MC/Trace next-state relations are unaffected.
- Final re-runs on the frozen MCSpec: `MC_crash.cfg` BFS (19,985,989 distinct, depth 32, budget),
  `MC_membership.cfg` BFS (15,878,379 distinct, depth 41, budget), `MC_std.cfg` and
  `MC_norestore.cfg` simulations (20-min budgets) — no violations.
- Final regression: 24/24 traces pass on the frozen spec; 8/8 mutations regenerated from the current
  `elect_seize_leadership.ndjson` are rejected at the mutated event.

## Result
Trace validation and model checking converged for the frozen spec in 4 rounds (2 spec fixes from
model checking, 1 trace-wrapper abstraction fix, 1 base-Next environment fix). The terminating
reference configuration completes with no violation; all richer compositions are budget-limited
(LIMITED_COVERAGE). One release-semantics counterexample (self-seize + writes through the stale
Leader object) is recorded as an unresolved run outcome; per the V0 rule it is not a ledger entry.
