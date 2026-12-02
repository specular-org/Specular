# Modeling Brief: openraft (exact-old tree) — election, vote, membership, restart

Scope authority: `/work/scope.md` (case-011, V0 neutral prior). Source: `/work/source/`
(single neutral baseline commit). All citations are `path:line` relative to
`/work/source/openraft/src/` unless prefixed otherwise. Analysis is code-only: the
code-analysis archaeology phase (git history, issues, PRs) was skipped by the
experiment override and replaced by structural + deep code reading
(see `analysis-report.md`).

## 1. System Overview

- **System**: openraft `0.10.0-alpha.21` (workspace `Cargo.toml:2`), Rust, async.
- **Scale**: ~40.5 KLOC non-test Rust in `openraft/src`; the modeled core is
  `engine/` (5.3 KLOC), `core/` (7.8 KLOC), `proposer/`, `vote/`, `raft_state/`,
  `membership/`, `quorum/`, `progress/` (~8 KLOC together).
- **Category**: **Category A (Distributed / Message-Passing)** — a crash-fault-tolerant
  Raft whose safety-relevant behavior is RPC handling (vote / append-entries),
  persisted vote + log, joint-consensus membership and restart.
  `bft-analysis.md` does not apply (no Byzantine adversary; scope says no forgery).
- **Protocol**: Raft with openraft-specific deviations:
  1. **Vote = (leader_id, committed)**, not (term, votedFor). A *committed* vote is a
     granted leader; an *uncommitted* vote is a candidate/voted-for
     (`vote/vote.rs:17-23`). Ordering via `RefVote::partial_cmp`
     (`vote/ref_vote.rs:40-56`): compare leader ids, tie-break by `committed`.
  2. **Two leader-id modes**: `leader_id_adv` (default; total order on
     `(term,node_id)`, several leaders per term allowed, `vote/leader_id/leader_id_cmp.rs:30-34`)
     and `leader_id_std` (`term` total, same-term different-node incomparable,
     `leader_id_cmp.rs:15-28`; committed id = term only, `leader_id_std.rs`).
     Tests use `adv` (memstore `stores/memstore/src/lib.rs:85-90`, feature
     `single-term-leader` selects std).
  3. **Candidate and Leader are separate objects** (`engine/engine_impl.rs:84-93`):
     a Leader may coexist with a newer Candidate of the same node
     ("seize leadership", `ExternalCommand::Elect` has no is-leader guard,
     `core/raft_core.rs:1616-1623`).
  4. **Self-vote is asynchronous**: the candidate's own grant arrives as a
     `Notification::VoteResponse` emitted only after `SaveVote` executes for a
     pending (uncommitted) vote (`core/raft_core.rs:2138-2166`).
  5. **Vote leader lease**: a node whose vote is committed rejects vote requests while
     the lease is unexpired unless `leadership_transfer` (`engine/engine_impl.rs:288-298`).
  6. **Log-recency check before vote update**: `req.last_log_id >= my last_log_id`
     (`engine/engine_impl.rs:302-316`), then the generic `update_vote`
     (`engine/handler/vote_handler/mod.rs:105-150`).
  7. **Role is derived from (vote, effective membership)**:
     `calc_server_state` (`raft_state/mod.rs:416-440`), `is_leading`
     (`:453-455`, membership *contains* id and vote.node = id), `is_leader`
     (`:465-467`, plus committed). `update_internal_server_state`
     (`vote_handler/mod.rs:153-161`) runs after every accepted vote.
  8. **Membership** is a joint config `Vec<BTreeSet<NodeId>>` + node map
     (learners = nodes not in any config). Quorum = majority of *every* config
     (`quorum/quorum_set_impl.rs:12-24,38-45`). Changes go through
     `find_coherent` (`quorum/coherent_impl.rs:31-39`) so a uniform→uniform change
     is split into joint then uniform (`raft/api/management.rs` two-step call).
     `MembershipState` keeps `{committed, effective}` (`raft_state/membership_state/mod.rs`),
     updated on append (`:189-206`), truncate (`:223-240`), commit (`:130-148`).
     Only one uncommitted config at a time (`change_handler.rs:54-66`).
  9. **`has_log_id` treats every index ≤ local committed as present**
     (`raft_state/log_state_reader.rs:23-35`) — used by prev-log check and
     conflict search on followers.
  10. **Removed leader** keeps leading until the removing config commits; a separate
      `StepDownWatcher` then sends `RefreshServerState` (`core/step_down_watcher.rs:114-151`,
      `core/raft_core.rs:1660-1690`, `engine/engine_impl.rs:495-508`).
  11. **Restart**: `StorageHelper::get_initial_state` (`storage/helper.rs:87-...`)
      reloads vote, log, committed (`read_committed`), membership (last two
      membership entries after applied, `:329-...`); `Engine::startup`
      (`engine/engine_impl.rs:136-182`) restores leadership immediately when the
      persisted vote is a committed own vote and `enable_leader_restore` (default
      `true`, `config/config.rs:581-583`), otherwise demotes the vote in memory only.
- **Concurrency model**: one `RaftCore` task per node processes one input at a time
  (`core/raft_core.rs:1194-1260`); after **each** `RaftMsg` or `Notification` the
  queued engine commands run (`process_raft_msg` threshold `0`, `:1268-1298`;
  `process_notification` `:1317-1346`). Replication streams and heartbeat workers
  are separate tasks (`replication/mod.rs:182-...`, `core/heartbeat/worker.rs`)
  that read the log store and a committed watch, and report back via
  notifications. Vote RPCs are spawned tasks (`core/raft_core.rs:1362-1430`).

### 1.1 Atomicity boundaries (drives action granularity)

| Step (one spec action) | Code | Why atomic |
|---|---|---|
| Handle one `RequestVote` incl. `SaveVote` and response release | `raft_core.rs:1483-1501` → `engine_impl.rs:273-327` → `run_command` `SaveVote` `:2138` | single core input; `save_vote` "must be persisted on disk before returning" (`storage/v2/raft_log_storage.rs:58-63`); response gated by `Condition::IOFlushed(vote)`; crash before flush ≡ message lost |
| Elect (`do_elect` + `SaveVote` + `SendVote` + self `VoteResponse` notification enqueued) | `engine_impl.rs:230-254`, `raft_core.rs:2138-2166,2203-2205,1362-1430` | same input; `SendVote` targets read `effective().voter_ids()` at execution in the same command batch |
| Handle one `VoteResponse` notification (incl. establish leader + blank append) | `raft_core.rs:1710-1730` → `engine_impl.rs:330-389,690-716` | single notification |
| Handle one AppendEntries request incl. vote update, truncate, append, commit update | `raft_core.rs:1503-1519` → `engine_impl.rs:395-437` | single core input; response gated by IOFlushed (memstore flushes synchronously, `stores/memstore/src/lib.rs:438-449`) |
| Leader local flush notification (self matching) | `raft_core.rs:1782-1805`, `replication_handler/mod.rs:458-480` | separate notification, later than the append |
| Replication-progress / HigherVote / HeartbeatProgress notifications | `raft_core.rs:1732-1749,1807-1825` | separate notifications |
| Send AppendEntries (stream / heartbeat worker) | `replication/mod.rs:160-180`, `core/heartbeat/worker.rs:104-115` | separate tasks reading store + watches |
| Restart (load + startup) | `storage/helper.rs:87-...`, `engine_impl.rs:136-182`, `raft_core.rs:301-312` | node start |

## 2. Scenarios

No candidate defect is asserted in this V0 prior (scope "V0 completion rule").
Scenarios below are *mechanism groupings for coverage*, each grounded in code.

### Scenario 1: Vote ordering, persistence and grant path

**Mechanism**: Every message's vote passes `update_vote` (`vote_handler/mod.rs:105-150`):
accept iff `vote >= local` under the partial order; persist only on strict increase
(`SaveVote`), otherwise only touch the lease; then re-derive role. Vote requests add a
lease check (`engine_impl.rs:288-298`) and a last-log-id check (`:302-316`) *before*
`update_vote`. Responses carry the responder's (possibly updated) vote and last log id.
**Evidence (code)**: `engine_impl.rs:273-327`; `raft_core.rs:1483-1501` (respond after
`IOFlushed(vote)`); `vote/ref_vote.rs:40-56`; `leader_id_cmp.rs:15-34`.
**Affected code paths**: `handle_vote_req`, `update_vote`, `update_internal_server_state`,
`become_following`, `SaveVote`.
**Suggested modeling approach**: variables `vote[n]` (persisted == in-memory, see §3.1),
messages `VReq/VResp`; `HandleVoteRequest` split into lease-reject / log-reject /
vote-accept / vote-reject branches; `VoteCmp` operator parameterised by `LeaderIdMode`.
**Priority**: High. **Rationale**: the core of the requested scope.

### Scenario 2: Candidate lifecycle and leader establishment

**Mechanism**: `do_elect` creates a `Candidate` snapshot (vote, last_log_id, effective
membership as quorum set, `engine_impl.rs:117-133`), self-grant arrives only via the
`SaveVote` notification, responses are filtered by `does_candidate_vote_match`
(leader-id only, `raft_core.rs:1930-1956`), granted responses must equal the candidate
vote exactly (`engine_impl.rs:347`), rejected responses lower `resp.vote` to
non-committed before `update_vote` (`:385-388`). On quorum, `establish_leader`
(`:690-716`) builds the Leader from the **candidate's** snapshot (`candidate.rs:112-...`,
`leader.rs:92-...` noop/last computation), refuses if an existing Leader object has a
vote not smaller (`establish_handler/mod.rs:21-45`), commits the vote via `update_vote`,
and appends a blank entry at `candidate.last_log_id.next_index()`.
**Evidence (code)**: as cited; `vote_handler/mod.rs:171-228` (`become_leader`
same-leader shortcut); `raft_core.rs:1869-1926` (election tick guards: not Leader,
is voter, enable_elect, single-voter rule); `raft_core.rs:1616-1623` (external elect
guard is only is_voter).
**Affected code paths**: `do_elect`, `handle_vote_resp`, `establish_leader`,
`EstablishHandler::establish`, `Candidate::into_leader`, `Leader::new`,
`leader_append_entries`, `handle_tick_election`, `ExternalCommand::Elect`.
**Suggested modeling approach**: `candidate[n]` record {vote, lastLog, cfg, granted};
`leader[n]` record {vote, cfg, last, noop, match}; actions `ElectionTimeout`,
`TriggerElect`, `HandleVoteResponse` (ignore / grant / grant+establish /
reject-update). Keep Leader+Candidate coexistence.
**Priority**: High.

### Scenario 3: Effective membership, joint quorum and membership evolution

**Mechanism**: Effective membership determines voters (who may elect, who is asked
for votes), leader progress set, and quorum. It changes on leader append
(`replication_handler/mod.rs:66-91` → `membership_state.append`), follower append of
the last two membership entries (`following_handler/mod.rs:189-207,297-...`),
truncation revert (`membership_state/mod.rs:223-240`), commit (`:130-148`), and
restart reload (`storage/helper.rs:329-...`). Change requests require
`effective == committed` (`change_handler.rs:54-66`) and use `find_coherent`
(`coherent_impl.rs:31-39`); `retain=false` drops removed voters from nodes
(`membership.rs:301-316`). A removed leader steps down only after the removing
config is committed (`step_down_watcher.rs:114-151,170-188`).
**Affected code paths**: `change_membership`, `write_entries`,
`ensure_writable_leader_handler`, `leader_append_entries`, `append_membership`,
`rebuild_progresses`, `following_handler::append_membership/truncate_logs`,
`MembershipState::{append,truncate,commit}`, `refresh_server_state`.
**Suggested modeling approach**: per-node `memb[n] = [committed, effective]` stored
memberships (log id + config); config = `[configs: Seq(SUBSET Server), nodes]`;
`ChangeMembership(l, goal)` and `AddLearner(l, x)`; `RefreshServerState(n)`.
**Priority**: High.

### Scenario 4: AppendEntries contact (vote, prev-log check, truncation, commit)

**Mechanism**: AppendEntries first runs `update_vote(req.vote)` (higher vote →
`HigherVote` reply), then `ensure_log_consecutive` (prev absent → truncate at prev
index and reply `Conflict`, `following_handler/mod.rs:116-141`), then append with
conflict search (`:64-114`); in all cases the core then calls `update_committed`
with `(req.vote, leader_commit)` (`raft_core.rs:1503-1519`), local committed =
`min(accepted.last, cluster_committed.last)` only if accepted vote ≥ cluster vote
(`raft_state/io_state.rs:257-...`). Leader side: replication `Ok(matching)` →
`update_matching` → quorum-accepted over the leader's progress quorum set →
commit only if the granted log id is from the current vote's leader
(`replication_handler/mod.rs:174-226`); `HigherVote` → `update_vote` only if the
sending leader vote still matches (`raft_core.rs:1732-1749`); heartbeat `Ok` only
updates the clock; `Conflict` only moves the search window.
**Priority**: High (needed for role transitions, recency and membership propagation).

### Scenario 5: Crash / restart

**Mechanism**: crash loses candidate, leader, server_state, accepted/cluster-committed
IO state; restart reloads persisted vote, log, committed and recomputes membership;
`startup` restores a committed own vote as Leader (default) or demotes it in memory
(`engine_impl.rs:136-182`). Restarted leader computes `noop_log_id` from
`by_last_leader` (`raft_state/mod.rs:475-487`, `leader.rs:92-...`).
**Priority**: Medium-High (scope: "relevant crash/restart behavior", follower restart test).

## 3. Modeling Recommendations

### 3.1 Model (with rationale)

| What | Why | How |
|---|---|---|
| Vote with leader-id modes | scope "vote ordering" | `VoteCmp(a,b)` returning "lt"/"eq"/"gt"/"nc"; constant `LeaderIdMode \in {"adv","std"}` |
| Vote persistence | scope "persistence abstraction" | `vote[n]` is persisted at the handler step (save_vote is synchronous and responses wait for flush); crash before flush ≡ dropped input. Startup demotion is in-memory only and is re-derived on every restart, so a separate persisted copy is not needed (documented in §3.2) |
| Log persistence | scope "persistence abstraction" | `log[n]` durable on append (memstore flushes inside `append`); async-flush window not modeled (§3.2) |
| Accepted / cluster-committed IO ids | follower commit rule | `accepted[n]` (IOId: vote-kind or log-kind), `clusterCommitted[n]` |
| Committed log id + `MembershipState` | effective config, change gating | `committed[n]`, `memb[n]` |
| Candidate object | scope "candidate state" | `candidate[n]` |
| Leader object incl. progress quorum set and matching | establishment, commit, membership | `leader[n]` |
| Stored `server_state` | role transitions are lazily recomputed | `serverState[n]` updated only where `update_server_state_if_changed` / `startup` run |
| Messages | scope | bag `msgs`: `VReq, VResp, AEReq, AEResp`; `AEReq.hb` distinguishes heartbeat path |
| Crash state | scope | `up[n]`; `Crash(n)`, `Restart(n)` |
| Election triggers | election phases | `ElectionTimeout(n)` (tick guards), `TriggerElect(n)` (external, voter-only guard), `Initialize(n)` (initialize + elect) |
| Membership evolution | scope | `ChangeMembership(l, goal)`, `AddLearner(l, x)`, `RefreshServerState(n)` |
| Client write | entries other than blank/membership appear in tests | `ClientWrite(l)` appends a normal entry (no payload) |

### 3.2 Do Not Model (with rationale)

| What | Why |
|---|---|
| Timer durations, election-timeout randomisation, `smaller_log_timeout`, `seen_greater_log` | scope excludes precise timeout duration; these only delay elections. Election timeout and lease expiry are nondeterministic |
| Leader lease *duration* | abstracted to a nondeterministic branch in `HandleVoteRequest` when the local vote is committed |
| Metrics, runtime stats, `StepDownWatcher` delay, transfer step inside step-down | scope exclusions / timing only |
| Leadership transfer (`TransferLeaderRequest`, `leadership_transfer=true` vote requests) | not among the scope's election phases nor its baseline tests; its only vote-path effect is bypassing the lease branch, which the nondeterministic lease abstraction already allows. Requests are modeled with `transfer = FALSE` |
| Snapshot build / install / purge, state machine apply contents | out of scope (no snapshot in scope list); committed index is kept, applied content is not |
| Linearizable read / lease read | not election/membership |
| Asynchronous log flush window (`append` returns before `callback`) | the in-tree test store flushes synchronously; modeling a separate durable prefix would add per-node state not exercised by any baseline trace. Recorded as a coverage limit, not as a proven property |
| Replication batching, binary search (`searching_end`), inflight ids, stream ids, backoff | transport/optimisation detail; the model over-approximates the sender's choice of `prev` (any index ≥ matching) and treats conflict replies as no-op on leader state |
| Out-of-band storage edits made by tests (e.g. `single_follower_restart` rewrites the vote) | not protocol; represented only as an explicit environment step in `Trace.tla` |
| Serialization, transport framing, RPC timeouts | scope exclusions; RPC failure ≡ message loss |
| Debug-assertion panics | base.tla follows release-build semantics (debug_assert! compiled out). Several engine paths rely only on debug assertions (e.g. `try_leader_handler` vote order, `engine_impl.rs:811-816`; `append_membership` role check, `replication_handler/mod.rs:68-77`; `accept_log_io` vote order, `raft_state/mod.rs:264-273`). MC.tla exposes a `DebugAssertions` switch that drops the leader-handler steps that would panic in debug builds (the tests run debug builds) |

## 4. Proposed Extensions (beyond textbook Raft)

| Extension | Variables | Purpose | Scope / Contract |
|---|---|---|---|
| Committed-flag vote | `vote` | openraft vote semantics | scope vote ordering |
| Leader-id mode | constant `LeaderIdMode` | adv vs std ordering | `leader_id_cmp.rs` |
| Separate candidate / leader objects | `candidate`, `leader`, `serverState` | coexistence, lazy role | `engine_impl.rs:84-93` |
| Joint membership state | `memb`, log membership entries | effective config, joint quorum | scope |
| IO-id commit rule | `accepted`, `clusterCommitted`, `committed` | follower commit | `io_state.rs:257` |
| Restart with leader restore | `up`, constant `EnableLeaderRestore` | restart behavior | `engine_impl.rs:136-182` |

## 5. Proposed Invariants

| Invariant | Type | Description | Targets |
|---|---|---|---|
| `TypeOK` | Structural | types/ranges of the node-local state | all |
| `ElectionSafety` | Safety | no two live Leader objects with the same *committed* leader id (meaningful in std mode; in adv mode the node id is part of the id) | S1, S2 |
| `LogMatching` | Safety | same log id at the same index ⇒ identical entries and prefixes | S4 |
| `CommittedEntryPresent` | Safety | the local committed log id exists in the local log | S4, S5 |
| `CommittedAgreement` | Safety | logs agree on every index ≤ both nodes' committed index (observable state-machine safety) | S2, S4, S5 |
| `LeaderVoteIsOwn` | Structural | a Leader object holds a committed vote of its own node | S2 |
| `CandidateVoteIsOwn` | Structural | a Candidate object holds an uncommitted vote of its own node | S2 |
| `VoteNotBelowLeaderOrCandidate` | Structural | local vote ≥ the live Leader object's vote; a live Candidate carries the current vote | S1, S2 |
| `MembershipStateConsistent` | Structural | `memb.committed ≤ memb.effective`; both point at matching membership entries in the local log (the code debug-asserts the committed membership is never truncated) | S3 |
| `GrantedVoteResponsesFromCandidateVoters` | Structural (implementation precondition of `grant_by`'s `expect`) | a matching granted vote response comes from a voter of the candidate's config | S2 |
| `LeaderLastMatchesLog` | Structural (implementation assumption) | a live Leader's `last_log_id` equals the local last log id (new indexes are assigned from it) | S2, S5 |
| `LeaderRoleHasLeaderObject` | Structural | a stored `Leader` role is backed by a Leader object | S2, S3 |
| `VoteMonotonic` | Safety (action) | a node's vote only increases, except the in-memory startup demotion | S1, S5 |
| `CommittedMonotonic` | Safety (action) | the local committed id never decreases, including across restart | S4, S5 |

Leader completeness is checked in its observable form (`CommittedAgreement`,
`CommittedEntryPresent`) rather than with a history variable, to keep the reference
state space finite and small.

No liveness property is proposed: the scope forbids progress claims without a
grounded fairness assumption, and election progress depends on timer randomness.

## 6. Findings Pending Verification

### 6.1 Model-Checkable

None recorded. Per the scope's V0 completion rule, this prior contains no findings,
reproductions or expected outcomes. Scenario coverage is provided by the reference
model-checking configuration (see `spec/brief-coverage.md`).

### 6.2 Defect Ledger

| ID | Location | Trigger | Wrong behavior | Evidence | Category | Verification | Scenario | Known |
|----|----------|---------|----------------|----------|----------|--------------|----------|-------|

(empty — `defect-ledger.json` is `{"defects": []}` by the V0 neutrality rule)

## 7. Reference Pointers

- `analysis-report.md` (structural map, atomicity, per-function notes)
- Key files: `engine/engine_impl.rs:117-437,690-716`, `engine/handler/vote_handler/mod.rs:105-247`,
  `engine/handler/following_handler/mod.rs:64-207`, `engine/handler/replication_handler/mod.rs:66-226,458-480`,
  `engine/handler/leader_handler/mod.rs:56-105`, `proposer/candidate.rs`, `proposer/leader.rs:92-...`,
  `raft_state/mod.rs:229-487`, `raft_state/membership_state/{mod.rs,change_handler.rs}`,
  `membership/membership.rs:188-400`, `core/raft_core.rs:1362-1519,1704-1926,2068-2210`,
  `storage/helper.rs:87-...`, `core/step_down_watcher.rs`.
- Baseline tests (scope): `tests/tests/elect/t10_elect_compare_last_log.rs`,
  `tests/tests/elect/t11_elect_seize_leadership.rs`, `tests/tests/membership/t20_change_membership.rs`,
  `tests/tests/membership/t30_elect_with_new_config.rs`,
  `tests/tests/life_cycle/t50_follower_restart_does_not_interrupt.rs`,
  `tests/tests/life_cycle/t50_single_follower_restart.rs`; additional existing old tests in the
  membership-change category: `tests/tests/membership/t20_change_membership.rs`
  (`change_with_turn_removed_voter_to_learner`, retain = true) and
  `tests/tests/membership/t31_remove_leader.rs` (`remove_leader_manual_step_down`). Not usable:
  `t31_remove_leader::remove_leader` (relies on leadership transfer, excluded) and
  `t30_commit_joint_config::commit_joint_config_during_012_to_234` (starts two Raft instances with
  the same node id).
