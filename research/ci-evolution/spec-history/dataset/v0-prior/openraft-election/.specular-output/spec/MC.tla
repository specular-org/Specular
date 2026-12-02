---------------------------------- MODULE MC ----------------------------------
\* Model-checking wrapper for base.tla (openraft exact-old election/membership model).
\* Bounds only non-deterministic injections (elections by term, external elect, client
\* writes, membership proposals, heartbeats, crashes, message loss); reactive handlers
\* (vote/append handlers, responses, local IO, refresh, restart) are unbounded.
EXTENDS base

CONSTANTS
    InitNode,           \* node that receives `initialize`
    InitMembers,        \* initial voter set passed to `initialize`
    MaxTerm,            \* elections only while vote.term < MaxTerm
    MaxLogLen,          \* client writes / membership proposals only while log shorter
    MaxTriggerElect,    \* ExternalCommand::Elect budget
    MaxClientWrite,
    MaxMembChange,      \* ChangeMembership + AddLearner budget
    MaxHeartbeat,
    MaxCrash,
    MaxDrop,
    MaxMsgs,            \* bound on in-flight messages (state constraint)
    DebugAssertions     \* TRUE: model debug-build semantics of try_leader_handler (see below)

VARIABLE cnt

mcVars == <<vars, cnt>>

MCInit ==
    /\ Init
    /\ cnt = [trigger |-> 0, write |-> 0, mbr |-> 0, hb |-> 0, crash |-> 0, drop |-> 0]

Inc(k) == cnt' = [cnt EXCEPT ![k] = @ + 1]

MCInitialize ==
    /\ Initialize(InitNode, InitMembers)
    /\ UNCHANGED cnt

MCElectionTimeout(n) ==
    /\ vote[n].term < MaxTerm
    /\ ElectionTimeout(n)
    /\ UNCHANGED cnt

MCTriggerElect(n) ==
    /\ cnt.trigger < MaxTriggerElect
    /\ vote[n].term < MaxTerm
    /\ TriggerElect(n)
    /\ Inc("trigger")

MCHandleVoteRequest(n) ==
    \E m \in BagToSet(msgs) : \E b \in BOOLEAN :
        /\ HandleVoteRequest(n, m, b)
        /\ UNCHANGED cnt

MCHandleVoteResponse(n) ==
    \E m \in BagToSet(msgs) :
        /\ HandleVoteResponse(n, m)
        /\ UNCHANGED cnt

MCHandleAppendEntriesRequest(n) ==
    \E m \in BagToSet(msgs) :
        /\ HandleAppendEntriesRequest(n, m)
        /\ UNCHANGED cnt

MCHandleAppendEntriesResponse(n) ==
    \E m \in BagToSet(msgs) :
        /\ HandleAppendEntriesResponse(n, m)
        /\ UNCHANGED cnt

\* Replication stream send, restricted to what next_send produces for small logs:
\*  - start = calc_mid(matching_next, searching_end) = matching_next whenever the search window
\*    is < 16 entries (progress/entry/mod.rs:122-168, calc_mid), i.e. prev = matching;
\*  - one replication payload in flight per target: next_send returns Err while inflight is set
\*    (progress/entry/mod.rs:126-128); inflight is cleared when the response (or an RPC error,
\*    modeled as message loss) is handled;
\*  - the payload reaches the current last log id (end = min(start + max_payload, last_next)).
\* Partial batches / stale commit values are allowed by base.tla and exercised by traces.
ReplInFlight(l, t) ==
    \E m \in BagToSet(msgs) :
        \/ (m.type = "AEReq" /\ m.from = l /\ m.to = t /\ ~m.hb /\ m.vote = leader[l].vote)
        \/ (m.type = "AEResp" /\ m.from = t /\ m.to = l /\ ~m.hb /\ m.lvote = leader[l].vote)

MCSendAppendEntries(l, t) ==
    /\ leader[l] /= Nil
    /\ ~ReplInFlight(l, t)
    /\ SendAppendEntries(l, t, leader[l].match[t].idx, Len(log[l]), committed[l])
    /\ UNCHANGED cnt

\* Engine::try_leader_handler (engine_impl.rs:802-824) is the entry for client writes,
\* membership proposals and heartbeat broadcast. It only checks that a Leader object exists;
\* its vote-order check `leader.committed_vote >= state.vote` is a debug_assert!. With
\* DebugAssertions = TRUE (debug builds, as in the tests) a violating call panics, so the MC
\* drops those steps; with FALSE (release builds) the call proceeds as in base.tla.
LeaderHandlerUsable(n) ==
    /\ leader[n] /= Nil
    /\ DebugAssertions => VoteGE(leader[n].vote, vote[n])

MCSendHeartbeat(l, t) ==
    /\ cnt.hb < MaxHeartbeat
    /\ LeaderHandlerUsable(l)
    /\ SendHeartbeat(l, t, leader[l].match[t], committed[l])
    /\ Inc("hb")

MCHandleLocalIO(n) ==
    /\ HandleLocalIO(n, accepted[n].lid)
    /\ UNCHANGED cnt

MCClientWrite(n) ==
    /\ cnt.write < MaxClientWrite
    /\ LeaderHandlerUsable(n)
    /\ Len(log[n]) < MaxLogLen
    /\ ClientWrite(n)
    /\ Inc("write")

MCChangeMembership(n) ==
    \E g \in SUBSET Server :
        /\ cnt.mbr < MaxMembChange
        /\ Len(log[n]) < MaxLogLen
        /\ LeaderHandlerUsable(n)
        /\ ChangeMembership(n, g)
        /\ Inc("mbr")

MCAddLearner(n) ==
    \E x \in Server :
        /\ cnt.mbr < MaxMembChange
        /\ Len(log[n]) < MaxLogLen
        /\ LeaderHandlerUsable(n)
        /\ AddLearner(n, x)
        /\ Inc("mbr")

MCRefreshServerState(n) ==
    /\ RefreshServerState(n)
    /\ UNCHANGED cnt

MCCrash(n) ==
    /\ cnt.crash < MaxCrash
    /\ Crash(n)
    /\ Inc("crash")

MCRestart(n) ==
    /\ Restart(n)
    /\ UNCHANGED cnt

MCDrop ==
    \E m \in BagToSet(msgs) :
        /\ cnt.drop < MaxDrop
        /\ DropMessage(m)
        /\ Inc("drop")

MCNext ==
    \/ MCInitialize
    \/ \E n \in Server :
        \/ MCElectionTimeout(n)
        \/ MCTriggerElect(n)
        \/ MCHandleVoteRequest(n)
        \/ MCHandleVoteResponse(n)
        \/ MCHandleAppendEntriesRequest(n)
        \/ MCHandleAppendEntriesResponse(n)
        \/ MCHandleLocalIO(n)
        \/ MCClientWrite(n)
        \/ MCChangeMembership(n)
        \/ MCAddLearner(n)
        \/ MCRefreshServerState(n)
        \/ MCCrash(n)
        \/ MCRestart(n)
    \/ \E l, t \in Server :
        \/ MCSendAppendEntries(l, t)
        \/ MCSendHeartbeat(l, t)
    \/ MCDrop

MCSpec == MCInit /\ [][MCNext]_mcVars

\* State constraint: bound in-flight messages.
MsgBound == BagCardinality(msgs) <= MaxMsgs

-----------------------------------------------------------------------------
\* Action properties

\* A vote only grows, except the in-memory demotion at startup when leader restore is disabled
\* (engine_impl.rs:153-166).
VoteMonotonic ==
    [][\A n \in Server :
        vote'[n] /= vote[n] =>
            \/ VoteGT(vote'[n], vote[n])
            \/ (~up[n] /\ up'[n] /\ vote'[n] = NonCommitted(vote[n]))]_mcVars

\* The local committed log id never decreases (also across restart).
CommittedMonotonic ==
    [][\A n \in Server : LidGE(committed'[n], committed[n])]_mcVars

-----------------------------------------------------------------------------
\* Reachability / non-vacuity probes (each is EXPECTED to be violated when checked as an
\* invariant in a separate probe run; they are not safety properties).
ProbeNoLeader == \A n \in Server : leader[n] = Nil
ProbeNoCommitBeyondInit == \A n \in Server : committed[n].idx <= 1
ProbeNoJointConfig == \A n \in Server : Len(memb[n].effective.cfg.cfgs) <= 1
ProbeNoRestartedLeader == ~(\E n \in Server : leader[n] /= Nil /\ cnt.crash > 0)
ProbeNoTruncation == \A n \in Server : \A m \in BagToSet(msgs) : m.type /= "AEResp" \/ m.result /= "conflict"
ProbeNoHigherVoteReply == \A m \in BagToSet(msgs) : m.type /= "AEResp" \/ m.result /= "higher"
ProbeNoTwoLeaders == Cardinality({n \in Server : leader[n] /= Nil}) <= 1
ProbeNoLeaseReject == \A m \in BagToSet(msgs) :
    ~(m.type = "VResp" /\ ~m.granted /\ m.vote.committed)
\* An in-flight AppendEntries whose entries conflict with the receiver's uncommitted log: its
\* handling takes the first-conflict truncation path (following_handler/mod.rs:79-90).
ProbeNoConflictingAppend ==
    ~\E m \in BagToSet(msgs) :
        /\ m.type = "AEReq"
        /\ \E k \in DOMAIN m.entries :
              LET i == m.prev.idx + k IN
              /\ i <= Len(log[m.to])
              /\ i > committed[m.to].idx
              /\ log[m.to][i] /= m.entries[k]
ProbeNoRemovedLeaderStepDown == \A n \in Server :
    ~(up[n] /\ leader[n] = Nil /\ vote[n].node = n /\ vote[n].committed)
=============================================================================
