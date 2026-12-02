# Instrumentation guide (openraft exact-old, Category A)

All changes live in `harness/patches/instrumentation.patch`, a `git diff` of
`/work/work-source` against its neutral baseline commit (`b41ce98`). `/work/source` is
never touched. `apply.sh` applies the patch idempotently; `clean.sh` reverts the work copy.

## Files touched by the patch

| File (work-source) | What was added |
|---|---|
| `openraft/src/tla_trace.rs` (new; copy in `harness/src/`) | NDJSON writer (`OPENRAFT_TLA_TRACE`), JSON helpers for votes, log ids, entries, memberships, engine post-state snapshot |
| `openraft/src/lib.rs` | `pub(crate) mod tla_trace;` |
| `openraft/src/engine/engine_impl.rs` | two scratch fields on `Engine`: `tla_vote_branch` (set in the lease / log / vote branches of `handle_vote_req`) and `tla_ae_result` (set in `handle_append_entries`); never read by protocol code |
| `openraft/src/core/raft_core.rs` | `tla_emit` helper + hooks: Startup, Shutdown, Initialize, Elect (tick/external), HandleVoteRequest, HandleVoteResponse, HandleAppendEntriesRequest, HandleHigherVote, HandleLocalIO, HandleReplicationProgress, RefreshServerState, ClientWrite/ChangeMembership |
| `openraft/src/replication/stream_state.rs` | `SendAppendEntries` in `next_request` |
| `openraft/src/core/heartbeat/worker.rs` | `SendHeartbeat` before `stream_append` |
| `tests/tests/life_cycle/t50_single_follower_restart.rs` | `TestSetVote` environment line after the test rewrites the stored vote |

## Adjusting instrumentation

- **Add a field to an event**: extend the `format!` at the hook in `raft_core.rs` (or the
  state snapshot in `tla_trace::engine_state_json`), then read it in `Trace.tla`.
- **New event type**: call `self.tla_emit("<Name>", msg_json)` at the code point
  (post-state is captured automatically); add a wrapper `T<Name>` to `TraceNext`.
- **Move a capture point**: hooks capture request fields before the engine call and the
  post-state after it; keep that order to match the base action's pre/post semantics.
- **Rebuild and re-run**: `bash harness/run.sh [key ...]` (rebuilds automatically), then
  `bash harness/validate_traces.sh` (TLC state under `/dev/shm/specular-init-case-011`).

## Capture levels

- Full post-state for every RaftCore event (runs in the core task with engine access).
- Sender tasks (replication stream, heartbeat worker) emit message fields only
  (`state: {}`); they cannot read engine state. Trace.tla checks the sent message against
  the leader's model state (entries = leader log slice, `leader_commit <= committed`).
