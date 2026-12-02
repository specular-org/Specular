--------------------------------- MODULE Trace ---------------------------------
\* Trace validation spec for the openraft exact-old election/membership model.
\* Each NDJSON event (tag = "trace") is consumed by exactly one wrapper that calls the
\* corresponding base.tla action with parameters taken from the event and then checks the
\* node's post-state against event.state (see instrumentation-spec.md for the mapping).
\* Log ids in the trace use openraft indexes; spec index = openraft index + 1
\* (None is encoded as index -1, i.e. spec index 0).

EXTENDS base, Json, IOUtils, Sequences, TLC

JsonFile ==
    IF "JSON" \in DOMAIN IOEnv THEN IOEnv.JSON
    ELSE "../traces/trace.ndjson"

TraceLog == TLCEval(
    LET all == ndJsonDeserialize(JsonFile)
    IN SelectSeq(all, LAMBDA x : "tag" \in DOMAIN x /\ x.tag = "trace" /\ "event" \in DOMAIN x))

ASSUME Len(TraceLog) > 0

TraceServer == TLCEval({TraceLog[k].event.nid : k \in 1..Len(TraceLog)})

VARIABLE l

traceVars == <<vars, l>>

E == TraceLog[l].event
IsEvent(name) == l <= Len(TraceLog) /\ E.name = name

-----------------------------------------------------------------------------
\* Conversions from trace JSON to spec values
ToVote(j) == VoteRec(j.term, j.node, j.committed)
ToLid(j) == IF j.index < 0 THEN NoLid ELSE LogId(j.term, j.node, j.index + 1)
ToSet(s) == {s[i] : i \in DOMAIN s}
ToCfg(j) == [cfgs |-> [i \in 1..Len(j.cfgs) |-> ToSet(j.cfgs[i])], nodes |-> ToSet(j.nodes)]
ToEntry(j) == Entry(j.term, j.node, j.type, IF j.type = "membership" THEN ToCfg(j.membership) ELSE EmptyCfg)
ToEntries(s) == [i \in 1..Len(s) |-> ToEntry(s[i])]

\* Entries carried in a message must be consecutive from prev
EntriesIndexed(prev, s) == \A i \in 1..Len(s) : s[i].index + 1 = prev.idx + i

-----------------------------------------------------------------------------
\* Initial state: every node is down; its persisted state is what its first Startup loads.
FirstStartup(n) ==
    LET ks == {k \in 1..Len(TraceLog) : TraceLog[k].event.name = "Startup" /\ TraceLog[k].event.nid = n}
    IN TraceLog[CHOOSE k \in ks : \A j \in ks : k <= j].event.msg.loaded

TraceInit ==
    /\ l = 1
    /\ up = [n \in Server |-> FALSE]
    /\ vote = [n \in Server |-> ToVote(FirstStartup(n).vote)]
    /\ log = [n \in Server |-> ToEntries(FirstStartup(n).log)]
    /\ committed = [n \in Server |-> ToLid(FirstStartup(n).committed)]
    /\ memb = [n \in Server |-> InitMemb]
    /\ serverState = [n \in Server |-> "Learner"]
    /\ candidate = [n \in Server |-> Nil]
    /\ leader = [n \in Server |-> Nil]
    /\ accepted = [n \in Server |-> IOIdNew(ToVote(FirstStartup(n).vote))]
    /\ clusterCommitted = [n \in Server |-> NoCC]
    /\ msgs = EmptyBag

-----------------------------------------------------------------------------
\* Post-state validation of the acting node (all fields the instrumentation captures).
LastLidOf(lg) == IF Len(lg) = 0 THEN NoLid ELSE LogId(lg[Len(lg)].term, lg[Len(lg)].node, Len(lg))

ValidateLeader(n, j) ==
    IF ~j.present THEN leader'[n] = Nil
    ELSE /\ leader'[n] /= Nil
         /\ leader'[n].vote = ToVote(j.vote)
         /\ leader'[n].last = ToLid(j.last)
         /\ leader'[n].noop = ToLid(j.noop)
         /\ ToSet([i \in DOMAIN j.progress |-> j.progress[i].id]) = ProgNodes(leader'[n].cfg)
         /\ \A i \in DOMAIN j.progress : leader'[n].match[j.progress[i].id] = ToLid(j.progress[i].matching)

ValidateCandidate(n, j) ==
    IF ~j.present THEN candidate'[n] = Nil
    ELSE /\ candidate'[n] /= Nil
         /\ candidate'[n].vote = ToVote(j.vote)
         /\ candidate'[n].lastLog = ToLid(j.last)
         /\ candidate'[n].granted = ToSet(j.granted)

ValidatePostState(n) ==
    LET s == E.state IN
    /\ vote'[n] = ToVote(s.vote)
    /\ serverState'[n] = s.server_state
    /\ LastLidOf(log'[n]) = ToLid(s.last_log_id)
    /\ committed'[n] = ToLid(s.committed)
    /\ memb'[n].effective.lid = ToLid(s.membership.effective.log_id)
    /\ memb'[n].effective.cfg = ToCfg(s.membership.effective.config)
    /\ memb'[n].committed.lid = ToLid(s.membership.committed.log_id)
    /\ memb'[n].committed.cfg = ToCfg(s.membership.committed.config)
    /\ ValidateCandidate(n, s.candidate)
    /\ ValidateLeader(n, s.leader)

-----------------------------------------------------------------------------
\* Event wrappers

TStartup ==
    /\ IsEvent("Startup")
    /\ LET n == E.nid ld == E.msg.loaded IN
       /\ ~up[n]
       \* what the node loads equals what the model persisted
       /\ vote[n] = ToVote(ld.vote)
       /\ log[n] = ToEntries(ld.log)
       /\ committed[n] = ToLid(ld.committed)
       /\ Restart(n)
       /\ ValidatePostState(n)

TShutdown ==
    /\ IsEvent("Shutdown")
    /\ Crash(E.nid)

TInitialize ==
    /\ IsEvent("Initialize")
    /\ LET n == E.nid c == ToCfg(E.msg.membership) IN
       /\ Len(c.cfgs) = 1
       /\ c.nodes = c.cfgs[1]
       /\ Initialize(n, c.cfgs[1])
       /\ ValidatePostState(n)

TElect ==
    /\ IsEvent("Elect")
    /\ LET n == E.nid IN
       /\ IF E.msg.trigger = "tick" THEN ElectionTimeout(n) ELSE TriggerElect(n)
       /\ ValidatePostState(n)

THandleVoteRequest ==
    /\ IsEvent("HandleVoteRequest")
    /\ LET n == E.nid
           j == E.msg
           m == VReqMsg(j.from, n, ToVote(j.vote), ToLid(j.last_log_id))
           resp == VRespMsg(n, j.from, ToVote(j.resp.vote), j.resp.granted, ToLid(j.resp.last_log_id), ToVote(j.vote))
       IN
       /\ ~j.transfer
       /\ HandleVoteRequest(n, m, j.branch = "lease")
       /\ BagIn(resp, msgs')
       /\ ValidatePostState(n)

THandleVoteResponse ==
    /\ IsEvent("HandleVoteResponse")
    /\ LET n == E.nid
           j == E.msg
           m == VRespMsg(j.target, n, ToVote(j.vote), j.granted, ToLid(j.last_log_id), ToVote(j.candidate_vote))
       IN
       /\ HandleVoteResponse(n, m)
       /\ ValidatePostState(n)

TSendAppendEntries ==
    /\ IsEvent("SendAppendEntries")
    /\ LET n == E.nid
           j == E.msg
           prev == ToLid(j.prev_log_id)
           ents == ToEntries(j.entries)
           m == AEReqMsg(n, j.to, ToVote(j.vote), prev, ents, ToLid(j.leader_commit), FALSE)
       IN
       /\ EntriesIndexed(prev, j.entries)
       /\ SendAppendEntries(n, j.to, prev.idx, prev.idx + Len(ents), ToLid(j.leader_commit))
       /\ BagIn(m, msgs')

\* Abstraction gap (graceful shutdown): replication / heartbeat tasks are separate tasks and can
\* still emit a send after their node's RaftCore stopped (observed in
\* follower_restart_does_not_interrupt re-runs). Such a send belongs to the dead incarnation;
\* the model treats it as lost (like the responses Crash drops). It must still be consistent with
\* the stopped node's persisted vote (the leader vote it was sending with) and persisted log.
TStaleSend ==
    /\ IsEvent("SendAppendEntries") \/ IsEvent("SendHeartbeat")
    /\ LET n == E.nid j == E.msg prev == ToLid(j.prev_log_id) ents == ToEntries(j.entries) IN
       /\ ~up[n]
       /\ ToVote(j.vote) = vote[n]
       /\ EntriesIndexed(prev, j.entries)
       /\ prev.idx + Len(ents) <= Len(log[n])
       /\ (prev.idx = 0 \/ LidEq(LidAt(Local(n), prev.idx), prev))
       /\ ents = SubSeq(log[n], prev.idx + 1, prev.idx + Len(ents))
       /\ LidLE(ToLid(j.leader_commit), committed[n])
       /\ UNCHANGED vars

TSendHeartbeat ==
    /\ IsEvent("SendHeartbeat")
    /\ LET n == E.nid
           j == E.msg
           m == AEReqMsg(n, j.to, ToVote(j.vote), ToLid(j.prev_log_id), <<>>, ToLid(j.leader_commit), TRUE)
       IN
       /\ SendHeartbeat(n, j.to, ToLid(j.prev_log_id), ToLid(j.leader_commit))
       /\ BagIn(m, msgs')

ExpectedAEResp(n, j, hb) ==
    LET r == j.result IN
    IF r.result = "ok" THEN AERespMsg(n, j.from, ToVote(j.vote), hb, "ok", ToLid(r.log_id), NoLid)
    ELSE IF r.result = "conflict" THEN AERespMsg(n, j.from, ToVote(j.vote), hb, "conflict", ToLid(r.log_id), NoLid)
    ELSE AERespMsg(n, j.from, ToVote(j.vote), hb, "higher", NoLid, ToVote(r.vote))

THandleAppendEntriesRequest ==
    /\ IsEvent("HandleAppendEntriesRequest")
    /\ LET n == E.nid
           j == E.msg
           prev == ToLid(j.prev_log_id)
       IN
       /\ EntriesIndexed(prev, j.entries)
       \* the receiver cannot tell a heartbeat from a replication request
       /\ \E hb \in BOOLEAN :
            LET m == AEReqMsg(j.from, n, ToVote(j.vote), prev, ToEntries(j.entries), ToLid(j.leader_commit), hb)
            IN /\ InFlight(m)
               /\ HandleAppendEntriesRequest(n, m)
               /\ BagIn(ExpectedAEResp(n, j, hb), msgs')
       /\ ValidatePostState(n)

THandleReplicationProgress ==
    /\ IsEvent("HandleReplicationProgress")
    /\ LET n == E.nid j == E.msg IN
       IF j.result = "error"
       THEN \* RPC error: no response message; only the inflight slot is reset (not modeled)
            /\ UNCHANGED vars
            /\ ValidatePostState(n)
       ELSE /\ \E m \in BagToSet(msgs) :
                 /\ m.type = "AEResp" /\ m.from = j.target /\ m.to = n
                 /\ m.result = j.result
                 /\ m.lid = ToLid(j.log_id)
                 /\ (j.result = "ok" => ~m.hb)
                 /\ HandleAppendEntriesResponse(n, m)
            /\ ValidatePostState(n)

THandleHigherVote ==
    /\ IsEvent("HandleHigherVote")
    /\ LET n == E.nid j == E.msg IN
       /\ \E m \in BagToSet(msgs) :
            /\ m.type = "AEResp" /\ m.from = j.target /\ m.to = n
            /\ m.result = "higher"
            /\ m.lvote = ToVote(j.leader_vote)
            /\ m.hvote = ToVote(j.higher)
            /\ HandleAppendEntriesResponse(n, m)
       /\ ValidatePostState(n)

THandleLocalIO ==
    /\ IsEvent("HandleLocalIO")
    /\ LET n == E.nid IN
       /\ HandleLocalIO(n, ToLid(E.msg.upto))
       /\ ValidatePostState(n)

RECURSIVE AppendNormalK(_, _, _)
AppendNormalK(n, st, k) == IF k = 0 THEN st ELSE AppendNormalK(n, LeaderAppend(n, st, "normal", EmptyCfg), k - 1)

TClientWrite ==
    /\ IsEvent("ClientWrite")
    /\ LET n == E.nid k == E.msg.count IN
       /\ IF k = 1 THEN ClientWrite(n)
          ELSE /\ up[n] /\ leader[n] /= Nil
               /\ SetLocal(n, AppendNormalK(n, Local(n), k))
               /\ UNCHANGED <<up, msgs>>
       /\ ValidatePostState(n)

TChangeMembership ==
    /\ IsEvent("ChangeMembership")
    /\ LET n == E.nid c == ToCfg(E.msg.membership) eff == EffCfg(Local(n)) IN
       /\ E.msg.count = 1
       \* the proposed config is one the change handler can derive from the effective config
       /\ \/ \E g \in SUBSET Server : \E r \in BOOLEAN : c = ChangeVoters(eff, g, r)
          \/ \E x \in Server : c = AddNodeCfg(eff, x)
       /\ ProposeMembership(n, c)
       /\ ValidatePostState(n)

TRefreshServerState ==
    /\ IsEvent("RefreshServerState")
    /\ RefreshServerState(E.nid)
    /\ ValidatePostState(E.nid)

\* Environment step (not protocol): a test rewrites the persisted vote of a stopped node
\* (tests/tests/life_cycle/t50_single_follower_restart.rs).
TTestSetVote ==
    /\ IsEvent("TestSetVote")
    /\ LET n == E.nid IN
       /\ ~up[n]
       /\ vote' = [vote EXCEPT ![n] = ToVote(E.msg.vote)]
       /\ UNCHANGED <<up, log, committed, memb, serverState, candidate, leader,
                      accepted, clusterCommitted, msgs>>

TraceNext ==
    \/ /\ l <= Len(TraceLog)
       /\ \/ TStartup
          \/ TShutdown
          \/ TInitialize
          \/ TElect
          \/ THandleVoteRequest
          \/ THandleVoteResponse
          \/ TSendAppendEntries
          \/ TSendHeartbeat
          \/ TStaleSend
          \/ THandleAppendEntriesRequest
          \/ THandleReplicationProgress
          \/ THandleHigherVote
          \/ THandleLocalIO
          \/ TClientWrite
          \/ TChangeMembership
          \/ TRefreshServerState
          \/ TTestSetVote
       /\ l' = l + 1
    \/ /\ l > Len(TraceLog)
       /\ UNCHANGED traceVars

TraceSpec == TraceInit /\ [][TraceNext]_traceVars /\ WF_traceVars(TraceNext)

TraceMatched == <>(l > Len(TraceLog))

TraceAlias == [l |-> l, event |-> IF l <= Len(TraceLog) THEN TraceLog[l].event.name ELSE "END",
               nid |-> IF l <= Len(TraceLog) THEN TraceLog[l].event.nid ELSE -1,
               vote |-> vote, serverState |-> serverState, log |-> log, committed |-> committed,
               candidate |-> candidate, leader |-> leader, memb |-> memb, up |-> up]
=============================================================================
