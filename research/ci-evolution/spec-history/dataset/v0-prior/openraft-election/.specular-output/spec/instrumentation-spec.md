# Instrumentation Spec — openraft exact-old (Category A, single-file NDJSON)

Instrumented tree: `/work/work-source` only (patch:
`harness/patches/instrumentation.patch`, relative to the neutral baseline commit
`b41ce98`). Source lines below are baseline (`/work/source/openraft/src/...`) line
numbers. No protocol behavior is changed: the hooks only read engine state and
append NDJSON lines.

## 1. Trace Event Schema

Envelope (one line per event, written under a process-wide mutex, flushed per line):

```json
{"tag":"trace","ts":<unix-nanos>,"seq":<n>,
 "event":{"name":"<Action>","nid":<node id>,"state":{...post-state...},"msg":{...}}}
```

- `tag` is always `"trace"`; `ts` is the real wall clock; `seq` a process-global counter
  (`-1` for the single test-side environment event).
- Output file: `$OPENRAFT_TLA_TRACE` (unset ⇒ tracing disabled, zero effect).
- Node ids are the test's `u64` ids and are used directly as spec `Server` elements.
- **Log ids** `{"term","node","index"}` use openraft indexes; `None` is encoded as
  `{"term":0,"node":-1,"index":-1}`. Trace.tla maps index `i` to spec index `i+1`
  (`None` ↦ spec index 0 = `NoLid`). Term/node are parsed from the committed leader id
  Display (`T{term}-N{node}` in adv mode).
- **Votes** `{"term","node","committed"}` from `RaftVote::leader_id()` / `is_committed()`.
- **Entries** `{"term","node","index","type":"blank|normal|membership","membership":{cfgs,nodes}}`.
- **Membership** `{"cfgs":[[ids]...],"nodes":[ids]}` (`get_joint_config()`, `nodes()`).

### State fields (`event.state`, captured after the step, from the Engine)

| Trace field | Implementation source | TLA+ variable |
|---|---|---|
| `vote` | `state.vote_ref()` | `vote[n]` |
| `server_state` | `state.server_state` (Debug) | `serverState[n]` |
| `last_log_id` | `state.last_log_id()` | last log id of `log[n]` |
| `committed` | `state.committed()` (apply_progress.accepted) | `committed[n]` |
| `membership.effective.{log_id,config}` | `membership_state.effective()` | `memb[n].effective` |
| `membership.committed.{log_id,config}` | `membership_state.committed()` | `memb[n].committed` |
| `candidate.{present,vote,last,granted}` | `engine.candidate_ref()` | `candidate[n]` |
| `leader.{present,vote,last,noop,progress[{id,matching}]}` | `engine.leader_ref()` | `leader[n]` |

Send events (`SendAppendEntries`, `SendHeartbeat`) run in replication / heartbeat tasks
and carry `state: {}` (those tasks have no access to the engine); Trace.tla validates
the sent message against the leader's model state instead.

## 2. Action-to-Code Mapping

| Spec action (Trace wrapper) | Event name | Code location (baseline) | Trigger point | `msg` fields | Notes |
|---|---|---|---|---|---|
| `Restart` (`TStartup`) | `Startup` | `core/raft_core.rs:301-312` `do_main` | `loaded` captured **before** `engine.startup()`, state **after** it, before `run_engine_commands` | `loaded.{vote,committed,log[entries]}` (log read from the store) | first Startup of a node seeds Trace `TraceInit` persisted state |
| `Crash` (`TShutdown`) | `Shutdown` | `core/raft_core.rs:1216-1219` `runtime_loop` shutdown branch | on receiving shutdown | — | responses addressed to the node are dropped by `Crash` |
| `Initialize` (`TInitialize`) | `Initialize` | `core/raft_core.rs:867-870` `handle_initialize` | after `engine.elect()` | `membership` | Initialize + elect are one handler step |
| `ElectionTimeout` / `TriggerElect` (`TElect`) | `Elect` | `core/raft_core.rs:1925` (`handle_tick_election`), `:1619` (`ExternalCommand::Elect`) | after `engine.elect()` | `trigger: tick|external` | SendVote targets and self VoteResponse are produced by the same step |
| `HandleVoteRequest` | `HandleVoteRequest` | `core/raft_core.rs:1483-1501` | after `engine.handle_vote_req` | `from, vote, last_log_id, transfer, branch: lease|log|vote, resp.{vote,granted,last_log_id}` | `branch` recorded inside `engine_impl.rs:288-326`; `branch=lease` selects `leaseValid=TRUE` |
| `HandleVoteResponse` | `HandleVoteResponse` | `core/raft_core.rs:1724-1729` | after `engine.handle_vote_resp` (only when `does_candidate_vote_match`) | `target, vote, granted, last_log_id, candidate_vote` | ignored (stale) notifications are not emitted; their messages stay in the bag |
| `SendAppendEntries` | `SendAppendEntries` | `replication/stream_state.rs:117-119` (`next_request`) | after the request is built (after backoff), before it is yielded to the network | `to, vote, prev_log_id, entries, leader_commit` | sender task; `nid` = leader id |
| `SendHeartbeat` | `SendHeartbeat` | `core/heartbeat/worker.rs:104-116` | before `stream_append` | `to, vote, prev_log_id, leader_commit` | heartbeat flag `hb=TRUE` |
| `HandleAppendEntriesRequest` | `HandleAppendEntriesRequest` | `core/raft_core.rs:1503-1519` | after `update_committed` | `from, vote, prev_log_id, entries, leader_commit, result.{result: ok|conflict|higher, log_id|vote}` | result recorded in `engine_impl.rs:405` |
| `HandleAppendEntriesResponse` (ok/conflict) (`THandleReplicationProgress`) | `HandleReplicationProgress` | `core/raft_core.rs:1807-1813` | after `update_progress` (only if a Leader exists) | `target, result: ok|conflict|error, log_id, inflight` | `error` (RPC failure) = no message, no modeled state change |
| `HandleAppendEntriesResponse` (higher) (`THandleHigherVote`) | `HandleHigherVote` | `core/raft_core.rs:1732-1749` | after the conditional `update_vote` | `target, higher, leader_vote, matched` | |
| `HandleLocalIO` | `HandleLocalIO` | `core/raft_core.rs:1782-1805` | after `update_local_progress`, only when it advances the leader's own matching | `upto` | |
| `ClientWrite` | `ClientWrite` | `core/raft_core.rs:596-650` `write_entries` | after `leader_append_entries` | `count` | Trace applies `count` leader appends |
| `ProposeMembership` (`ChangeMembership`/`AddLearner`) | `ChangeMembership` | `core/raft_core.rs:541-562` → `write_entries` | after `leader_append_entries` | `membership, count` | Trace checks the config is derivable by `ChangeVoters`/`AddNodeCfg` |
| `RefreshServerState` | `RefreshServerState` | `core/raft_core.rs:1676` | after `engine.refresh_server_state()` | — | |
| (environment) `TTestSetVote` | `TestSetVote` | `tests/tests/life_cycle/t50_single_follower_restart.rs:52` | after the test rewrites the stopped node's stored vote | `vote` | not a protocol action; Trace-only |

Not traced (no state change in the model, or not exercised): `HeartbeatProgress`
(leader clock only), ignored `VoteResponse` notifications, `DropMessage` (RPC loss is
inferred: an un-received message simply stays in the bag).

## 3. Special Considerations

- **Atomic handler steps.** An event is emitted after the engine call inside one RaftCore
  input; the commands of that input (SaveVote, SendVote, AppendEntries IO) run right
  after (threshold 0). The model treats handler + command batch as one step.
- **Self vote.** `Elect` adds the self `VoteResponse` that the `SaveVote` command emits
  (`raft_core.rs:2155-2166`); its handling appears as a separate `HandleVoteResponse`
  event with `target = nid`, `last_log_id = None`.
- **Concurrent sender tasks.** Replication / heartbeat tasks read the store and a
  committed watch; their `leader_commit` may lag the leader's committed id, which
  base.tla allows (`commit ≤ committed`). Partial batches are allowed (`lastIdx` param).
- **Heartbeat vs replication at the receiver.** The follower cannot distinguish them;
  Trace quantifies over `hb`.
- **Response matching at the leader.** `ReplicationProgress` does not carry the stream's
  leader vote; Trace matches the AppendEntries response by sender, result and log id.
- **Startup state.** `loaded.committed` is `read_committed()` (memstore saves it), matching
  the model's persisted committed id.
- **Lingering sender tasks after shutdown.** A replication/heartbeat task may emit a send after
  its RaftCore stopped; Trace.tla (`TStaleSend`) accepts it only if it matches the stopped node's
  persisted vote and log, and treats it as lost.
- **Out-of-band storage edit.** `single_follower_restart` rewrites the stored vote; a
  test-side `TestSetVote` line records it (environment step only).
