# Analysis Report — openraft exact-old (case-011 V0 prior)

## 0. Method and coverage statement

- **Inputs used**: `/work/source/` (read-only), `/work/scope.md`. No git history,
  issues, PRs, release notes, papers or network material were consulted (experiment
  override 1). The code-analysis *archaeology* phase was therefore skipped and replaced
  by structural reconnaissance plus deep reading of the in-scope paths.
- **Category**: A (distributed / message passing, crash-fault tolerant Raft).
- **Files read in full or near-full**: `engine/engine_impl.rs`,
  `engine/handler/{vote_handler,following_handler,replication_handler,leader_handler,establish_handler,server_state_handler}/mod.rs`,
  `proposer/{candidate,leader,leader_state}.rs`, `vote/{vote,ref_vote}.rs`,
  `vote/leader_id/{leader_id_adv,leader_id_std,leader_id_cmp}.rs`,
  `raft_state/mod.rs`, `raft_state/membership_state/{mod,change_handler}.rs`,
  `raft_state/io_state.rs` (commit calculation), `membership/membership.rs`
  (change/coherent paths), `quorum/{quorum_set_impl,coherent_impl}.rs`,
  `progress/vec_progress.rs` (update/quorum), `progress/entry/{mod,update}.rs`,
  `storage/helper.rs`, `core/step_down_watcher.rs`, and the relevant parts of
  `core/raft_core.rs` (main loop, vote fan-out, request handlers, notifications,
  election tick, command execution), `replication/{mod,stream_state}.rs`,
  `core/heartbeat/worker.rs`, `utime.rs`, `config/config.rs` (defaults),
  `stores/memstore/src/lib.rs` (test storage durability), `tests/tests/fixtures/mod.rs`.
- **Developer signals** (TODO/FIXME) in the modeled files were listed
  (`engine_impl.rs:68,78,146`, `vote_handler/mod.rs:121,188,234`,
  `replication_handler/mod.rs:82,237,354,417,452,474`, `candidate.rs:120`,
  `raft_core.rs:1618,1874`, ...). They are recorded as context only; per the V0
  neutrality rule none is promoted to a finding.

## 1. Structural map

| Component | Code | Role in the model |
|---|---|---|
| RaftCore event loop | `core/raft_core.rs:1194-1346` | one input at a time; commands run after each input (threshold 0) |
| Engine (pure state machine) | `engine/engine_impl.rs` | elect, vote req/resp, append entries, establish leader, startup |
| Vote handler | `engine/handler/vote_handler/mod.rs` | `update_vote`, role derivation, become leader/following |
| Following handler | `engine/handler/following_handler/mod.rs` | prev-log check, conflict truncation, append, membership append |
| Replication handler | `engine/handler/replication_handler/mod.rs` | matching, quorum commit, membership-driven progress rebuild |
| Leader handler | `engine/handler/leader_handler/mod.rs` | log id assignment and leader append |
| Proposer objects | `proposer/candidate.rs`, `proposer/leader.rs` | candidate snapshot; leader vote / last / noop / progress |
| Votes / leader ids | `vote/*` | partial order; adv vs std leader ids |
| Membership | `membership/membership.rs`, `quorum/*`, `raft_state/membership_state/*` | joint configs, coherent changes, committed/effective |
| IO progress | `raft_state/io_state*.rs`, `raft_state/mod.rs:247-346` | accepted log IO, cluster-committed, local committed |
| Storage contract / restart | `storage/v2/raft_log_storage.rs`, `storage/helper.rs` | durability, initial state reconstruction |
| Network fan-out | `core/raft_core.rs:1362-1430` (vote), `replication/*`, `core/heartbeat/*` | concurrent sender tasks |
| Step-down | `core/step_down_watcher.rs` | removed leader refresh |

## 2. Atomicity boundaries

1. **RaftCore input step**: `process_raft_msg` runs `run_engine_commands` after every
   message (`run_command_threshold = 0`, `raft_core.rs:1275-1294`);
   `process_notification` likewise (`:1338-1345`). Commands with unmet conditions are
   postponed: `Respond` commands go to a side queue and do not block others
   (`engine/engine_output.rs:61-95`); `UpdateIOProgress` with an unmet condition blocks
   the main queue (rare; it only arises in the follower no-new-entries path).
2. **Vote persistence**: `SaveVote` awaits `save_vote`, which must persist before
   returning (`storage/v2/raft_log_storage.rs:58-63`). All vote-dependent responses wait
   for `Condition::IOFlushed(IOId::new(vote))` (`raft_core.rs:1490-1500`,
   `vote_handler/mod.rs:81-88`). A crash between the in-memory update and the save is
   equivalent to the input never being processed (no response escapes).
3. **Log persistence**: `append` returns after buffering and calls the flush callback
   when durable (`raft_log_storage.rs:89-106`); AppendEntries responses wait for
   `IOFlushed(accepted)` (`engine_impl.rs:405-418`). The test store flushes
   synchronously inside `append` (`stores/memstore/src/lib.rs:438-449`). The model treats
   log writes as durable at the step (coverage limit noted in the brief).
4. **Self-vote**: produced by `SaveVote` for a pending vote
   (`raft_core.rs:2155-2166`) and consumed as a separate notification.
5. **Leader self-progress**: `update_local_progress` runs on the `LocalIO`
   notification (`raft_core.rs:1782-1805`), a step after the append.
6. **Sender tasks**: replication stream builds each request from the log store and a
   committed watch (`replication/stream_state.rs:73-120`), checking that the accepted
   IO's leader is still its leader; the heartbeat worker sends `prev = matching`,
   `leader_commit = committed` captured at broadcast (`core/heartbeat/worker.rs:104-116`).

## 3. Per-mechanism notes (baseline behavior, no defect claims)

### 3.1 Vote ordering
- `RefVote::partial_cmp` (`vote/ref_vote.rs:40-56`): equal leader ids → compare
  `committed`; incomparable leader ids (std, same term, different node) → a committed
  vote is greater than an uncommitted one, two uncommitted or two committed are
  incomparable.
- `update_vote` grants iff `vote >= local` (`vote_handler/mod.rs:109-116`); strictly
  greater votes are saved; equal votes only touch the lease (`:131-145`); role is then
  re-derived (`:147`).
- Candidate's rejected-response path lowers `resp.vote` to non-committed before
  `update_vote` (`engine_impl.rs:385-388`).

### 3.2 Election path
- Tick: skipped for a stored `Leader` role, non-voters, disabled election, and a single
  voter with an active candidate (`raft_core.rs:1869-1926`). External `Elect` only checks
  voter-ness (`:1616-1623`), so a Leader object may coexist with a newer Candidate.
- `do_elect`: term+1, candidate snapshot (vote, last log id, effective membership),
  `update_vote(new_vote)`, `SendVote` (`engine_impl.rs:230-254`). Vote requests go to
  `effective().voter_ids()` minus self at command time (`raft_core.rs:1362-1370`).
- `handle_vote_req`: lease check (only for a committed local vote and no transfer flag),
  log recency check `req.last_log_id >= my last_log_id`, then `update_vote`
  (`engine_impl.rs:273-327`).
- `handle_vote_resp`: grant only when `granted && resp.vote == candidate.vote`; quorum
  over the candidate's joint config (`candidate.rs:98-...`, `vec_progress.rs:177-246`);
  `grant_by` panics if the responder is not in the candidate's quorum set
  (`expect("target not in quorum set")`).
- `establish_leader`: candidate is taken; refused when an existing Leader object's vote
  is not smaller; Leader built from the candidate snapshot; vote committed via
  `update_vote`; blank appended at `candidate.last_log_id.next_index()`
  (`engine_impl.rs:690-716`, `proposer/leader.rs:92-...,180-...`).

### 3.3 Role transitions
- `calc_server_state` (`raft_state/mod.rs:416-440`) is applied only where
  `update_server_state_if_changed` is called; `startup` writes the role directly
  (`engine_impl.rs:169-175`); `append_membership` on the leader does not recompute it
  (`replication_handler/mod.rs:66-91`). A removed leader keeps leading until the
  `StepDownWatcher` triggers `refresh_server_state` (`core/step_down_watcher.rs:114-151`).

### 3.4 AppendEntries contact and commit
- Follower: `update_vote(req.vote)` → `HigherVote` on rejection; prev-log check with
  `has_log_id`, which treats any index ≤ local committed as present
  (`raft_state/log_state_reader.rs:23-35`); conflict truncates at `prev.index`
  (`following_handler/mod.rs:116-141`); otherwise accept IO, find first conflicting
  entry, truncate and append, apply the last two membership entries
  (`:64-114,146-207`). Then `update_committed(req.vote, leader_commit)` regardless of
  the outcome (`raft_core.rs:1503-1519`); local committed = min(accepted last,
  cluster committed) if accepted vote ≥ cluster vote (`io_state.rs:257-...`).
- Leader: `update_matching` → quorum-accepted over the progress quorum set (learners do
  not count) → commit only if the granted log id was proposed by the current vote's
  leader (`replication_handler/mod.rs:174-226`). `HigherVote` applies `update_vote`
  only if the stream's leader vote equals the current leader vote
  (`raft_core.rs:1732-1749`).

### 3.5 Membership
- `ChangeHandler::apply` requires `effective.log_id == committed.log_id`
  (`change_handler.rs:39-66`); `find_coherent` yields a joint config unless the goal is
  already one of the current configs (`coherent_impl.rs:31-39`); `retain=false` drops
  removed voters from the node map (`membership.rs:301-316`). `add_learner` is an
  `AddNodes` change with `retain=true`.
- `MembershipState::append` sets committed := previous effective
  (`membership_state/mod.rs:189-206`); `truncate` reverts effective to committed when the
  truncation reaches the effective entry (`:223-240`), with a debug assertion that the
  committed membership is never truncated.

### 3.6 Restart
- `get_initial_state` reloads vote (default `(0, self, uncommitted)`), committed
  (`read_committed`, saved by memstore), log ids, membership from the last two membership
  entries after the applied id or the state machine's membership
  (`storage/helper.rs:87-...,329-...`).
- `startup`: a committed own vote with membership containing the node restores the
  Leader immediately (default `enable_leader_restore = true`), possibly appending a
  blank; otherwise the vote is demoted in memory and the role is Follower/Learner
  (`engine_impl.rs:136-182`).

## 4. Modeling decisions (summary; details in modeling-brief.md)

- Message network: bag, delay/reorder/loss, no duplication or forgery.
- Lease and election timers: nondeterministic.
- Replication sender: base spec lets the sender choose any `prev` and batch end and a
  stale commit; MC restricts to what `next_send` produces for logs < 16 entries
  (`prev = matching`, one payload in flight, batch to the end).
- Defect ledger: intentionally empty (V0 neutrality rule).
