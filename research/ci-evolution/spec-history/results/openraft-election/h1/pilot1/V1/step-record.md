# Step record — run incr-206ad7549cb2 (CI revision 0f6bb9a3, "feat: add Pre-Vote")

Previous step: V0 (f4b5f61d). Disposition: **MODEL_CHANGE_REQUIRED** (decision table:
`analysis-report.md` §5.1).

## Key decisions

- **Model**: Pre-Vote is part of the modeled election path. New state `preCandidate` (a Candidate-like
  tally: hypothetical vote `(term+1, self)`, last log id, quorum config, granters), messages
  `PVReq`/`PVResp`, Actions `PreElect`, `HandlePreVoteRequest` (no side effects),
  `HandlePreVoteResponse` (quorum → `DoElect`, no role guard — as in the code),
  `NetDefaultPreVoteGrant` (network without `pre_vote`). `DoElect`, `BecomeFollowing`, `Crash`,
  restart clear the pre-candidate; `BecomeLeader`/`EstablishLeader` deliberately do not (code).
- **Config abstraction**: `PreVoteMode` "off"/"on"/"any" ("any" = runtime toggle or mixed per-node
  configs); `trigger().elect(pv)` modeled for both values irrespective of the config.
- **Abstractions that differ from the code**: pre-round restart rate limit and `set_greater_log`
  are time-only (abstracted); pre-vote RPC timeout = message loss; lease is the V0 nondeterministic
  branch, applied to pre-votes without the transfer exception.
- **Properties** (Update.tla): U1 `PreCandidateTracksVote`, U2
  `GrantedPreVoteResponsesFromPreCandidateVoters` (grant_by `expect`), U3
  `NoPreVoteElectionByEstablishedLeader` (checked with `AllowPreVoteTriggerOnLeader = FALSE`, so an
  operator's explicit seize of a leader is not counted), U4 `LeaderObjectNotBehindVote` (only in
  configs without external triggers). All V0 invariants rechecked with Pre-Vote on.
- **Harness**: V0 patch rebased (`git apply -3`, two raft_core.rs hunks redone); probes added for
  PreElect / HandlePreVoteRequest / HandlePreVoteResponse / `pre_candidate`;
  `SendAppendEntries` probe moved before the replication backoff (capture-timing fix).

## Findings

- **MC-1** (REPRODUCED, High, update-introduced): a pre-vote round started while the node is still
  a Candidate survives its own election; late grants make the new Leader `elect()` against itself →
  RaftCore panic (debug assertion `engine_impl.rs:977-982`) in debug builds; in release builds the
  stale Leader keeps heart-beating so the followers keep their leases and no write commits, or the
  node panics in `Candidate::grant_by` if it had removed itself from the voters.
  Evidence: `spec/confirmation-MC-1.md`, `spec/output/MC-1_*.log`, `spec/repro/`.
- **MC-2** (REPRODUCED, Medium, pre-existing — V0's unresolved release-semantics outcome):
  `trigger().elect(false)` on the current Leader keeps a stale Leader object (debug panic; release
  panic at establishment after a membership change). Control on f4b5f61d panics identically.
  Evidence: `spec/confirmation-MC-2.md`.
- **MC-3** (REPRODUCED, Medium, update-introduced; found in session 2 by the U-S4 hunt
  `Update_hunt_membership_cont.cfg` simulation): Pre-Vote rounds at the same term share one leader
  id, so a grant of an earlier round is tallied by a later one; after a membership change removed the
  responder, `Candidate::grant_by` panics (release builds too). Reproduced with
  `trigger().elect(true)` twice around `change_membership` plus a router delay (Level 1).
  Evidence: `spec/confirmation-MC-3.md`.
- **CR-1** (REPRODUCED, Medium, update-introduced, code review): a Pre-Vote node never adopts a
  higher term; in a mixed Pre-Vote cluster with one voter down the cluster can stay leaderless.
  Evidence: `spec/confirmation-CR-1.md`.
- Information only: `docs/protocol/pre_vote.md` contradicts the code about the default `pre_vote`
  result and `Unreachable` handling.

## Coverage limits / open risks

- See `spec/model-checking-report.md`: budget-limited runs are LIMITED_COVERAGE, not proofs; only
  `MC.cfg` (Pre-Vote off, fault-free) is exhaustive for its bounds.
- U-S4 (stale grants across rounds/membership) has no harness trace (model + MC-3 reproduction);
  U-S5 (network default grant) is model-only.
- The tick-driven variant of MC-1 is shown in the model and argued from code; the implementation
  reproduction uses `trigger().elect(true)` plus router RPC delays (Level 1).
- V0's release-semantics outcome (operator self-seize + writes through a stale Leader) is now
  finding MC-2; MC-1 reaches the same stale-Leader state without the operator command.
- Reproduction builds: use a separate cargo target dir per checkout (a shared one reused stale
  artifacts of another revision once; see `spec/confirmation-CR-1.md`).

## Session 2 (resume after the usage-limit interruption)

- Five TLC runs interrupted in session 1 were rerun from scratch (partial logs in
  `spec/output/interrupted-session1/`); all remaining update, discharge, hunt and inherited campaigns
  were run (`spec/model-checking-report.md`, ledger `spec/output/mc_runs.txt`).
- Monitor-only canaries added to `Update.tla` for U-S5, U-S6 and discharge non-vacuity; all reached.
  Lesson: with 3 voters any foreign pre-vote grant completes the quorum, so "partial tally" and
  "down peer in the granted set" states exist only in joint configs or as in-flight messages; an
  empty-log node's real grant also carries `NoLid` (check the echoed request vote).
- For later runs: a fix of MC-3 / MC-1 should make `Update_hunt_membership_cont*.cfg` and
  `Update_full.cfg` pass; rerun them first. Continuation cfgs (`*_cont*.cfg`) only exist to look
  past confirmed findings.

## History lookups

`/work/history` holds only V0; no earlier records changed a decision.
