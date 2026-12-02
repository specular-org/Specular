# Model-checking report — openraft exact-old V0 prior

All runs: TLC 2026.11.06, `MC.tla` over `base.tla`, BFS or simulation, 30-minute TLC budget
(`-t 30`) under an outer wait timeout, TLC state in `/dev/shm/specular-init-case-011/`
(removed by the wrapper after each run). Logs are in `spec/output/`. Trace validation of all
fresh traces preceded every model-checking verdict reported here (see `changelog.md`).

`LIMITED_COVERAGE` = a bounded or budget-limited run without a violation; it is not a proof.

## 1. Runs on the final spec

After these runs only base `Next` (unused by `MCSpec`) and probe-only operators in MC.tla were
edited, so every row below reflects the frozen `MCSpec` semantics.

| Config | Mode | Result | Distinct states | Depth | Queue left | Status |
|---|---|---|---|---|---|---|
| `MC.cfg` (reference: 3 voters, term ≤ 2, no injected faults) | BFS | completed, no error | 4,141,155 | 47 | 0 | bounded exhaustive (LIMITED_COVERAGE) |
| `MC_crash.cfg` (3 voters, term ≤ 2, 1 crash/restart) | BFS | 30-min budget, no error | 19,985,989 | 32 | 2,238,202 | LIMITED_COVERAGE |
| `MC_membership.cfg` (init {1,2}, add learner, joint + uniform, term ≤ 2) | BFS | 30-min budget, no error | 15,878,379 | 41 | 3,199,385 | LIMITED_COVERAGE |
| `MC_crash2.cfg` (2 voters, term ≤ 3, ext. elect, write, heartbeat, crash, loss; DebugAssertions) | BFS | 30-min budget, no error | 37,219,348 | 27 | 8,697,735 | LIMITED_COVERAGE |
| `MC_rich_dbg.cfg` (3 voters, term ≤ 3, all injections; DebugAssertions) | BFS | 30-min budget, no error | 31,922,481 | 18 | 22,205,529 | LIMITED_COVERAGE |
| `MC_rich_dbg.cfg` | simulation (depth ≤ 120) | 30-min budget, no error | 33,120,898 states checked, 252,236 traces (mean length 64) | — | — | LIMITED_COVERAGE |
| `MC_rich.cfg` (same bounds, release semantics) | simulation | **invariant violated** (`MembershipStateConsistent`, 30 states) | 26,544 checked | — | — | counterexample, see §2 |
| `MC_std.cfg` (std leader ids; DebugAssertions) | simulation (20 min) | budget reached, no error | 16,549,621 states checked, 134,685 traces (mean length 72) | — | — | LIMITED_COVERAGE |
| `MC_norestore.cfg` (leader restore off; DebugAssertions) | simulation (20 min) | budget reached, no error | 14,705,921 states checked, 111,979 traces (mean length 79) | — | — | LIMITED_COVERAGE |

## 2. Counterexample under release-build semantics (`output/MC_rich_release_sim.log`)

Recorded as a run outcome. Per the scope's V0 rule it is **not** entered in the defect ledger
and no reproduction or targeted campaign was created; it was not confirmed against the running
implementation.

- **Steps**: node 1 is Leader (term 2) → external `Elect` on node 1 (`raft_core.rs:1616-1623`
  only checks voter-ness) creates a term-3 Candidate while the term-2 Leader object remains
  (`vote_handler/mod.rs:153-161`, `is_leading` branch) → a membership proposal and a client write
  are appended through the term-2 Leader object (`try_leader_handler`, `engine_impl.rs:802-824`,
  checks only `leader.is_some()`; its vote-order check is a `debug_assert!`) → votes arrive →
  `establish_leader` builds the term-3 Leader from the candidate's `last_log_id` captured before
  those appends (`engine_impl.rs:117-133,690-716`, `candidate.rs:112-...`) → the term-3 blank is
  assigned the index already used by the term-2 membership entry and the store overwrites it
  (memstore `append` inserts by index), while `MembershipState.effective` still points at the
  overwritten entry → `MembershipStateConsistent` false.
- **Fidelity review** (spec-fidelity-checklist): every step maps to a code path; the only
  guards are debug assertions (`try_leader_handler` vote order, `append_membership` role check,
  `accept_log_io` vote order), which are compiled out in release builds and panic in debug builds
  (the tests run debug builds). An earlier variant of this counterexample (`LogMatching`, archived
  in `output/superseded_round2/`) depended on replicating the term-2 entries after the term-3 vote
  was saved; that step was a spec gap (Case B) and was removed by the stream-leader guard.
- **Classification**: unresolved model-level counterexample under release semantics (no Case B
  gap remaining that I could identify); under debug-assertion semantics (`DebugAssertions = TRUE`)
  the path is dropped and the same bounds show no violation within the budget.

## 3. Reachability / non-vacuity probes (`output/probes/`)

Each probe is an invariant expected to be violated; "reached" means TLC produced a witness.

| Config | Probe (negated reachability goal) | Result |
|---|---|---|
| MC.cfg | ProbeNoLeader (a Leader object exists) | reached, 5 states |
| MC.cfg | ProbeNoCommitBeyondInit (commit beyond the initial membership entry) | reached, 9 states |
| MC.cfg | ProbeNoTwoLeaders (two Leader objects coexist, different terms) | reached, 14 states |
| MC.cfg | ProbeNoHigherVoteReply (an AppendEntries `HigherVote` reply) | reached, 14 states |
| MC.cfg | ProbeNoLeaseReject (rejection by a node holding a committed vote) | reached, 8 states |
| MC.cfg | ProbeNoTruncation (an AppendEntries `Conflict` reply) | not reachable (exhaustive) |
| MC_membership.cfg | ProbeNoJointConfig (joint effective config) | reached, 12 states |
| MC_membership.cfg | ProbeNoRemovedLeaderStepDown (own committed vote without Leader object) | reached, 23 states |
| MC_crash.cfg | ProbeNoRestartedLeader (leadership after a crash) | reached, 6 states |
| MC_rich_dbg.cfg | ProbeNoTruncation (prev-mismatch `Conflict` reply) | not reached: BFS stopped at depth 18 / 42.7M states (background limit); simulation 48.2M states / 367k traces. Consistent with `next_send` for logs < 16 entries (prev = matching) |
| MC_rich_dbg.cfg | ProbeNoConflictingAppend (in-flight AppendEntries conflicting with the receiver's uncommitted log ⇒ first-conflict truncation path) | reached (simulation), 35 states |

Earlier runs on superseded spec versions (kept for audit): `output/round1_prefix/` (MC_crash and
MC_membership BFS before the stream guard, same results class: budget reached, no error),
`output/superseded_round2/` (MC_crash2 BFS stopped, MC_rich simulation `LogMatching` counterexample
that depended on the Case B gap).

## 4. Coverage statement

- The reference configuration is exhaustive only for its small bounds (3 nodes, term ≤ 2,
  no injected faults, ≤ 4 in-flight messages, maximal-batch replication with `prev = matching`).
- All fault/membership compositions are budget-limited (LIMITED_COVERAGE).
- No liveness property is checked (scope).
- Trace validation (24 fresh traces, all fully consumed) exercises: startup/restart incl. leader
  restore, external and timer elections, granted vote requests/responses, self votes, replication
  ok path, leader local flush, client writes, joint + uniform membership changes, learner retention,
  removed-leader refresh, RPC errors, stale sends after shutdown. It does not exercise vote
  rejections, AppendEntries conflict/higher-vote replies, HigherVote handling or heartbeats.
