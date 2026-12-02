-------------------------------- MODULE base --------------------------------
\* openraft (exact-old tree, 0.10.0-alpha.21) — election, vote ordering and
\* persistence, role transitions, log-recency checks, effective membership and
\* joint quorum, AppendEntries contact, crash/restart.
\*
\* Source root for citations: /work/source/openraft/src/ (paths relative to it).
\* Log index convention: spec index = openraft index + 1; spec index 0 = None.
\*
\* Atomicity: one action == one RaftCore input (RaftMsg or Notification) plus
\* the engine commands executed right after it (core/raft_core.rs:1268-1298,
\* 1317-1346: run_command_threshold = 0), or one replication/heartbeat task
\* send (replication/mod.rs:160-180, core/heartbeat/worker.rs:104-115).

EXTENDS Naturals, Integers, Sequences, FiniteSets, Bags, TLC

CONSTANTS
    Server,              \* node ids (naturals; node-id order matters in "adv" mode)
    LeaderIdMode,        \* "adv" (vote/leader_id/leader_id_adv.rs) | "std" (leader_id_std.rs)
    EnableLeaderRestore, \* config/config.rs:581-583 (default TRUE)
    RetainRemoved,       \* `retain` argument of change_membership (BOOLEAN)
    Nil                  \* model value: absent Candidate / Leader object

ASSUME LeaderIdMode \in {"adv", "std"}
ASSUME EnableLeaderRestore \in BOOLEAN
ASSUME RetainRemoved \in BOOLEAN


-----------------------------------------------------------------------------
\* Per-node persistent + volatile state
VARIABLES
    up,               \* crash state: RaftCore running
    vote,             \* RaftState.vote (persisted by SaveVote, raft_core.rs:2138-2166)
    log,              \* log entries (persisted by append/truncate; memstore is synchronous)
    committed,        \* local committed log id (apply_progress.accepted, raft_state/mod.rs:225-227)
    memb,             \* MembershipState {committed, effective} (raft_state/membership_state/mod.rs)
    serverState,      \* RaftState.server_state (stored, lazily recomputed)
    candidate,        \* Engine.candidate (engine/engine_impl.rs:93)
    leader,           \* Engine.leader   (engine/engine_impl.rs:86)
    accepted,         \* io_state.log_progress.accepted() (raft_state/mod.rs:247-280)
    clusterCommitted, \* io_state.cluster_committed (raft_state/io_state.rs:134)
    msgs              \* in-flight RPCs/responses (bag)

nodeVars == <<up, vote, log, committed, memb, serverState, candidate, leader,
              accepted, clusterCommitted>>
vars == <<nodeVars, msgs>>

-----------------------------------------------------------------------------
\* Log ids. Option<LogId>: idx = 0 represents None.
LogId(t, nd, i) == [term |-> t, node |-> nd, idx |-> i]
NoLid == LogId(0, -1, 0)

\* Committed leader id comparison (log ids carry the committed leader id).
\* adv: CommittedLeaderId = LeaderId(term,node_id), total order (leader_id_cmp.rs:30-34)
\* std: CommittedLeaderId = term (leader_id_std.rs CommittedLeaderId{term})
CLCmp(a, b) ==
    IF a.term < b.term THEN "lt"
    ELSE IF a.term > b.term THEN "gt"
    ELSE IF LeaderIdMode = "std" THEN "eq"
    ELSE IF a.node < b.node THEN "lt"
    ELSE IF a.node > b.node THEN "gt"
    ELSE "eq"
CLEq(a, b) == CLCmp(a, b) = "eq"

\* Option<LogId> ordering: None < Some; LogId derives (leader_id, index) (log_id/mod.rs:56-67)
LidCmp(a, b) ==
    IF a.idx = 0 /\ b.idx = 0 THEN "eq"
    ELSE IF a.idx = 0 THEN "lt"
    ELSE IF b.idx = 0 THEN "gt"
    ELSE LET c == CLCmp(a, b) IN
         IF c /= "eq" THEN c
         ELSE IF a.idx < b.idx THEN "lt"
         ELSE IF a.idx > b.idx THEN "gt"
         ELSE "eq"
LidEq(a, b) == LidCmp(a, b) = "eq"
LidLT(a, b) == LidCmp(a, b) = "lt"
LidLE(a, b) == LidCmp(a, b) \in {"lt", "eq"}
LidGT(a, b) == LidCmp(a, b) = "gt"
LidGE(a, b) == LidCmp(a, b) \in {"gt", "eq"}
LidMax(a, b) == IF LidGE(a, b) THEN a ELSE b
LidMin(a, b) == IF LidLE(a, b) THEN a ELSE b

-----------------------------------------------------------------------------
\* Votes: [term, node, committed] (vote/vote.rs:17-23).
VoteRec(t, nd, c) == [term |-> t, node |-> nd, committed |-> c]

\* Uncommitted leader id comparison.
\* adv: total (term,node) (leader_id_cmp.rs:30-34)
\* std: term; same term + different node => incomparable "nc" (leader_id_cmp.rs:15-28)
LeaderIdCmp(a, b) ==
    IF a.term < b.term THEN "lt"
    ELSE IF a.term > b.term THEN "gt"
    ELSE IF a.node = b.node THEN "eq"
    ELSE IF LeaderIdMode = "std" THEN "nc"
    ELSE IF a.node < b.node THEN "lt" ELSE "gt"

\* RefVote::partial_cmp (vote/ref_vote.rs:40-56)
VoteCmp(a, b) ==
    LET lc == LeaderIdCmp(a, b) IN
    IF lc = "eq" THEN
        (IF a.committed = b.committed THEN "eq"
         ELSE IF a.committed THEN "gt" ELSE "lt")
    ELSE IF lc = "nc" THEN
        (IF a.committed /\ ~b.committed THEN "gt"
         ELSE IF ~a.committed /\ b.committed THEN "lt"
         ELSE "nc")
    ELSE lc
VoteGE(a, b) == VoteCmp(a, b) \in {"gt", "eq"}
VoteGT(a, b) == VoteCmp(a, b) = "gt"
LeaderIdEq(a, b) == LeaderIdCmp(a, b) = "eq"
Committed(v) == [v EXCEPT !.committed = TRUE]
NonCommitted(v) == [v EXCEPT !.committed = FALSE]
\* vote.leader_id().to_committed() as a committed-leader-id record
VoteCL(v) == [term |-> v.term, node |-> v.node]

-----------------------------------------------------------------------------
\* IOId (raft_state/io_state/io_id.rs:59-90): Vote(uncommitted vote) | Log(committed vote, Option<LogId>)
IOIdNew(v) ==
    IF v.committed THEN [kind |-> "log", vote |-> v, lid |-> NoLid]
    ELSE [kind |-> "vote", vote |-> v, lid |-> NoLid]
LogIO(v, lid) == [kind |-> "log", vote |-> v, lid |-> lid]
\* IOId::partial_cmp: by vote, then last log id (io_id.rs:59-70)
IOIdCmp(a, b) ==
    LET c == VoteCmp(a.vote, b.vote) IN
    IF c = "eq" THEN LidCmp(a.lid, b.lid) ELSE c

\* accept_log_io (raft_state/mod.rs:254-280): update only if strictly greater
AcceptLogIO(cur, new) == IF IOIdCmp(new, cur) = "gt" THEN new ELSE cur

\* LogIOId (committed vote, Option<LogId>) for cluster_committed; None = has FALSE
NoCC == [has |-> FALSE, vote |-> VoteRec(0, -1, TRUE), lid |-> NoLid]
CCRec(v, lid) == [has |-> TRUE, vote |-> v, lid |-> lid]
\* derive(PartialOrd) on LogIOId: committed vote then log id; Option None < Some
CCGreater(a, b) ==
    IF ~a.has THEN FALSE
    ELSE IF ~b.has THEN TRUE
    ELSE LET c == VoteCmp(a.vote, b.vote) IN
         IF c = "gt" THEN TRUE
         ELSE IF c = "eq" THEN LidGT(a.lid, b.lid)
         ELSE FALSE

-----------------------------------------------------------------------------
\* Membership (membership/membership.rs). cfgs: joint config as a sequence of voter sets.
EmptyCfg == [cfgs |-> <<>>, nodes |-> {}]
Voters(c) == UNION {c.cfgs[i] : i \in DOMAIN c.cfgs}
\* Membership::contains — voter or learner (membership.rs:204-206)
CfgContains(c, n) == n \in c.nodes
\* Membership::is_voter (membership.rs:209-216)
CfgIsVoter(c, n) == n \in Voters(c)
\* joint quorum: majority (2*count > len) in every config (quorum_set_impl.rs:12-24,38-45)
IsQuorum(c, S) == \A i \in DOMAIN c.cfgs : 2 * Cardinality(S \cap c.cfgs[i]) > Cardinality(c.cfgs[i])
\* ids of the progress (voters + learners): VecProgress::new(quorum_set.ids(), learner_ids)
ProgNodes(c) == Voters(c) \cup c.nodes

StoredMemb(lid, c) == [lid |-> lid, cfg |-> c]
EmptySM == StoredMemb(NoLid, EmptyCfg)
InitMemb == [committed |-> EmptySM, effective |-> EmptySM]

\* Entries: [term, node, type \in {"blank","normal","membership"}, cfg]
Entry(t, nd, ty, c) == [term |-> t, node |-> nd, type |-> ty, cfg |-> c]

\* find_coherent (quorum/coherent_impl.rs:31-39)
FindCoherent(cfgs, goal) ==
    IF \E i \in DOMAIN cfgs : cfgs[i] = goal THEN <<goal>>
    ELSE IF Len(cfgs) > 0 THEN <<cfgs[Len(cfgs)], goal>>
    ELSE <<goal>>

\* Membership::change for ReplaceAllVoters(goal) / AddVoterIds (membership.rs:324-340, 353-379)
\* then next_coherent (membership.rs:301-316)
ChangeVoters(c, goal, retain) ==
    LET newCfgs == FindCoherent(c.cfgs, goal)
        newVoters == UNION {newCfgs[i] : i \in DOMAIN newCfgs}
        nodes2 == IF retain THEN c.nodes ELSE c.nodes \ (Voters(c) \ newVoters)
    IN [cfgs |-> newCfgs, nodes |-> nodes2]

\* AddNodes({x}) as used by add_learner (raft/api/management.rs add_learner: retain = true):
\* compute_target keeps cfgs, pops last config as target, next_coherent(last, true)
AddNodeCfg(c, x) ==
    LET target == c.cfgs[Len(c.cfgs)]
    IN [cfgs |-> FindCoherent(c.cfgs, target), nodes |-> c.nodes \cup {x}]

\* Membership::ensure_valid (membership.rs:247-273)
CfgValid(c) ==
    /\ Len(c.cfgs) > 0
    /\ \A i \in DOMAIN c.cfgs : c.cfgs[i] /= {}
    /\ Voters(c) \subseteq c.nodes

-----------------------------------------------------------------------------
\* Local state record helpers (per-node view of all node-local variables)
Local(n) == [vote |-> vote[n], log |-> log[n], committed |-> committed[n],
             memb |-> memb[n], ss |-> serverState[n], cand |-> candidate[n],
             ldr |-> leader[n], acc |-> accepted[n], cc |-> clusterCommitted[n]]

SetLocal(n, s) ==
    /\ vote' = [vote EXCEPT ![n] = s.vote]
    /\ log' = [log EXCEPT ![n] = s.log]
    /\ committed' = [committed EXCEPT ![n] = s.committed]
    /\ memb' = [memb EXCEPT ![n] = s.memb]
    /\ serverState' = [serverState EXCEPT ![n] = s.ss]
    /\ candidate' = [candidate EXCEPT ![n] = s.cand]
    /\ leader' = [leader EXCEPT ![n] = s.ldr]
    /\ accepted' = [accepted EXCEPT ![n] = s.acc]
    /\ clusterCommitted' = [clusterCommitted EXCEPT ![n] = s.cc]

LidAt(st, i) == IF i = 0 THEN NoLid ELSE LogId(st.log[i].term, st.log[i].node, i)
LastLid(st) == LidAt(st, Len(st.log))

\* has_log_id (raft_state/log_state_reader.rs:23-35): index <= committed => present
HasLogId(st, lid) ==
    IF lid.idx <= st.committed.idx THEN TRUE
    ELSE lid.idx <= Len(st.log) /\ LidEq(LidAt(st, lid.idx), lid)

EffCfg(st) == st.memb.effective.cfg

\* raft_state/mod.rs:453-467
IsLeading(n, st) == CfgContains(EffCfg(st), n) /\ st.vote.node = n
IsLeader(n, st) == IsLeading(n, st) /\ st.vote.committed
IsVoterSt(n, st) == CfgIsVoter(EffCfg(st), n)

\* calc_server_state (raft_state/mod.rs:416-440)
CalcServerState(n, st) ==
    IF IsLeader(n, st) THEN "Leader"
    ELSE IF IsLeading(n, st) THEN "Candidate"
    ELSE IF IsVoterSt(n, st) THEN "Follower"
    ELSE "Learner"

\* update_server_state_if_changed (server_state_handler/mod.rs:22-48)
UpdateSS(n, st) == [st EXCEPT !.ss = CalcServerState(n, st)]

\* MembershipState::append (membership_state/mod.rs:189-206)
MembAppend(m, sm) == [committed |-> m.effective, effective |-> sm]
\* MembershipState::truncate (membership_state/mod.rs:223-240): Some(since) <= effective.index
MembTruncate(m, since) ==
    IF m.effective.lid.idx /= 0 /\ since <= m.effective.lid.idx
    THEN [m EXCEPT !.effective = m.committed] ELSE m
\* MembershipState::commit (membership_state/mod.rs:130-148)
MembCommit(m, c) ==
    IF LidGE(c, m.effective.lid) /\ LidLT(m.committed.lid, m.effective.lid)
    THEN [m EXCEPT !.committed = m.effective] ELSE m

\* update_local_committed (raft_state/mod.rs:333-346)
UpdateLocalCommitted(st, c) ==
    IF LidGT(c, st.committed)
    THEN [st EXCEPT !.committed = c, !.memb = MembCommit(st.memb, c)]
    ELSE st

\* by_last_leader (engine/log_id_list.rs:405-425): first index of the last leader's run
FirstOfLastLeader(st) ==
    LET L == Len(st.log)
        lastl == LidAt(st, L)
    IN CHOOSE i \in 1..L :
        /\ \A j \in i..L : CLEq(LidAt(st, j), lastl)
        /\ (i = 1 \/ ~CLEq(LidAt(st, i - 1), lastl))

\* Leader::new (proposer/leader.rs:92-...): noop_log_id and last_log_id
NewLeaderRec(v, c, hasLast, firstLid, lastLid) ==
    LET cl == VoteCL(v)
        noop == IF hasLast /\ CLEq(firstLid, cl) THEN firstLid
                ELSE LogId(v.term, v.node, lastLid.idx + 1)
    IN [vote |-> v, cfg |-> c, last |-> lastLid, noop |-> noop,
        match |-> [s \in Server |-> NoLid]]

\* RaftState::new_leader (raft_state/mod.rs:475-487)
NewLeaderFromState(st) ==
    IF Len(st.log) = 0
    THEN NewLeaderRec(Committed(st.vote), EffCfg(st), FALSE, NoLid, NoLid)
    ELSE NewLeaderRec(Committed(st.vote), EffCfg(st), TRUE,
                      LidAt(st, FirstOfLastLeader(st)), LastLid(st))

\* Candidate::into_leader (proposer/candidate.rs:112-...): last_leader_log_ids = new_single(last)
IntoLeader(cand) ==
    NewLeaderRec(Committed(cand.vote), cand.cfg, cand.lastLog.idx /= 0,
                 cand.lastLog, cand.lastLog)

\* Quorum-accepted value of leader progress (VecProgress::update_with, vec_progress.rs:177-246):
\* greatest matching value granted by a quorum of the progress quorum set; learners do not count.
QuorumAccepted(L) ==
    LET vs == Voters(L.cfg)
        cands == {L.match[s] : s \in vs}
        ok == {x \in cands : IsQuorum(L.cfg, {s \in vs : LidGE(L.match[s], x)})}
    IN IF ok = {} THEN NoLid
       ELSE CHOOSE x \in ok : \A y \in ok : LidGE(x, y)

\* try_commit_quorum_accepted (replication_handler/mod.rs:207-226)
TryCommitQuorumAccepted(st, granted) ==
    IF granted.idx /= 0 /\ ~CLEq(VoteCL(st.vote), granted) THEN st
    ELSE LET newcc == CCRec(Committed(st.vote), granted)
             st1 == [st EXCEPT !.cc = IF CCGreater(newcc, st.cc) THEN newcc ELSE st.cc]
         IN UpdateLocalCommitted(st1, granted)

\* ReplicationHandler::update_matching (replication_handler/mod.rs:174-205)
\* progress.update_with returns Err when node is not in progress => no-op.
\* Updater::update_matching (progress/entry/update.rs:107-121) debug-asserts monotonic matching;
\* modeled as max to tolerate reordered delivery in the abstract network.
UpdateMatching(st, target, lid) ==
    IF target \notin ProgNodes(st.ldr.cfg) THEN st
    ELSE LET L1 == [st.ldr EXCEPT !.match[target] = LidMax(st.ldr.match[target], lid)]
             st1 == [st EXCEPT !.ldr = L1]
         IN TryCommitQuorumAccepted(st1, QuorumAccepted(L1))

\* rebuild_progresses (replication_handler/mod.rs:100-133): new progress over the effective config,
\* values kept for ids present in both, new ids start at None.
RebuildProgress(L, newCfg) ==
    [L EXCEPT !.cfg = newCfg,
              !.match = [s \in Server |->
                    IF s \in ProgNodes(newCfg) /\ s \in ProgNodes(L.cfg) THEN L.match[s] ELSE NoLid]]

\* LeaderHandler::leader_append_entries for one payload (leader_handler/mod.rs:56-105)
\* assign_log_ids (proposer/leader.rs:180-...): index = leader.last_log_id.next_index()
\* Log storage append writes entry at its assigned index (memstore BTreeMap insert,
\* stores/memstore/src/lib.rs:438-449).
LeaderAppend(n, st, ty, c) ==
    LET L == st.ldr
        i == L.last.idx + 1
        e == Entry(L.vote.term, L.vote.node, ty, c)
        newLid == LogId(L.vote.term, L.vote.node, i)
        newLog == [j \in 1..(IF i > Len(st.log) THEN i ELSE Len(st.log)) |->
                        IF j = i THEN e ELSE st.log[j]]
        L1 == [L EXCEPT !.last = newLid]
        st1 == [st EXCEPT !.log = newLog, !.ldr = L1,
                          !.acc = AcceptLogIO(st.acc, LogIO(L.vote, newLid))]
    IN IF ty = "membership"
       \* append_membership (replication_handler/mod.rs:66-91): membership_state.append + rebuild_progresses
       THEN LET st2 == [st1 EXCEPT !.memb = MembAppend(st1.memb, StoredMemb(newLid, c))]
            IN [st2 EXCEPT !.ldr = RebuildProgress(st2.ldr, c)]
       ELSE st1

\* become_leader (vote_handler/mod.rs:171-228)
BecomeLeader(n, st) ==
    IF st.ldr /= Nil /\ LeaderIdEq(st.ldr.vote, st.vote)
    THEN UpdateSS(n, [st EXCEPT !.ldr.vote = Committed(st.vote)])
    ELSE LET L == NewLeaderFromState(st)
             st1 == UpdateSS(n, [st EXCEPT !.ldr = L,
                                           !.acc = AcceptLogIO(st.acc, LogIO(L.vote, L.last))])
         IN IF LidLT(L.last, L.noop) THEN LeaderAppend(n, st1, "blank", EmptyCfg) ELSE st1

\* become_following (vote_handler/mod.rs:233-247)
BecomeFollowing(n, st) == UpdateSS(n, [st EXCEPT !.ldr = Nil, !.cand = Nil])

\* update_internal_server_state (vote_handler/mod.rs:153-161)
UpdateInternalServerState(n, st) ==
    IF IsLeader(n, st) THEN BecomeLeader(n, st)
    ELSE IF IsLeading(n, st) THEN st
    ELSE BecomeFollowing(n, st)

\* update_vote (vote_handler/mod.rs:105-150); SaveVote persists on strict increase.
UpdateVote(n, st, v) ==
    IF VoteGE(v, st.vote)
    THEN LET st1 == IF VoteGT(v, st.vote)
                    THEN [st EXCEPT !.vote = v, !.acc = AcceptLogIO(st.acc, IOIdNew(v))]
                    ELSE st
         IN [ok |-> TRUE, st |-> UpdateInternalServerState(n, st1)]
    ELSE [ok |-> FALSE, st |-> st]

\* truncate_logs (following_handler/mod.rs:166-187); since = spec index
TruncateLogs(n, st, since) ==
    IF since > Len(st.log) THEN st
    ELSE LET st1 == [st EXCEPT !.log = SubSeq(st.log, 1, since - 1),
                               !.memb = MembTruncate(st.memb, since)]
         IN IF st1.memb /= st.memb THEN UpdateSS(n, st1) ELSE st1

\* last_two_memberships among appended entries, applied in order (following_handler/mod.rs:189-207,297-...)
MembIdxs(ents, base) == {k \in DOMAIN ents : ents[k].type = "membership"}
AppendMembership(n, st, ents, base) ==
    LET ks == MembIdxs(ents, base)
        k2 == IF ks = {} THEN 0 ELSE CHOOSE k \in ks : \A j \in ks : j <= k
        ks1 == ks \ {k2}
        k1 == IF ks1 = {} THEN 0 ELSE CHOOSE k \in ks1 : \A j \in ks1 : j <= k
        SMk(k) == StoredMemb(LogId(ents[k].term, ents[k].node, base + k), ents[k].cfg)
        m1 == IF k1 /= 0 THEN MembAppend(st.memb, SMk(k1)) ELSE st.memb
        m2 == IF k2 /= 0 THEN MembAppend(m1, SMk(k2)) ELSE m1
    IN IF ks = {} THEN st ELSE UpdateSS(n, [st EXCEPT !.memb = m2])

\* FollowingHandler::append_entries (following_handler/mod.rs:64-114) with leader_vote = st.vote
FollowAppend(n, st, prev, ents) ==
    LET lastEnt == IF ents = <<>> THEN NoLid
                   ELSE LogId(ents[Len(ents)].term, ents[Len(ents)].node, prev.idx + Len(ents))
        last == LidMax(prev, lastEnt)
        st1 == [st EXCEPT !.acc = AcceptLogIO(st.acc, LogIO(st.vote, last))]
        EntLid(k) == LogId(ents[k].term, ents[k].node, prev.idx + k)
        conflicts == {k \in DOMAIN ents : ~HasLogId(st1, EntLid(k))}
        since == IF conflicts = {} THEN 0 ELSE CHOOSE k \in conflicts : \A j \in conflicts : k <= j
    IN IF since = 0 THEN st1
       ELSE LET st2 == TruncateLogs(n, st1, prev.idx + since)
                newEnts == SubSeq(ents, since, Len(ents))
                st3 == [st2 EXCEPT !.log = st2.log \o newEnts]
            IN AppendMembership(n, st3, newEnts, prev.idx + since - 1)

\* RaftState::update_committed (raft_state/mod.rs:305-319) + do_calculate_local_committed (io_state.rs:257-...)
UpdateCommitted(st, ccNew) ==
    LET cc1 == IF CCGreater(ccNew, st.cc) THEN ccNew ELSE st.cc
        local == IF ~cc1.has THEN NoLid
                 ELSE IF st.acc.kind = "vote" THEN NoLid
                 ELSE IF VoteGE(st.acc.vote, cc1.vote) THEN LidMin(st.acc.lid, cc1.lid)
                 ELSE NoLid
    IN UpdateLocalCommitted([st EXCEPT !.cc = cc1], local)

-----------------------------------------------------------------------------
\* Messages
VReqMsg(from, to, v, last) ==
    [type |-> "VReq", from |-> from, to |-> to, vote |-> v, last |-> last, transfer |-> FALSE]
VRespMsg(from, to, v, granted, last, candVote) ==
    [type |-> "VResp", from |-> from, to |-> to, vote |-> v, granted |-> granted,
     last |-> last, candVote |-> candVote]
AEReqMsg(from, to, v, prev, ents, commit, hb) ==
    [type |-> "AEReq", from |-> from, to |-> to, vote |-> v, prev |-> prev,
     entries |-> ents, commit |-> commit, hb |-> hb]
\* result \in {"ok","conflict","higher"}; lid = matching (ok) / conflict prev (conflict); hvote for higher
AERespMsg(from, to, lvote, hb, result, lid, hvote) ==
    [type |-> "AEResp", from |-> from, to |-> to, lvote |-> lvote, hb |-> hb,
     result |-> result, lid |-> lid, hvote |-> hvote]

Send(m) == msgs' = msgs (+) SetToBag({m})
SendSet(S) == msgs' = msgs (+) SetToBag(S)
InFlight(m) == BagIn(m, msgs)
DiscardBag(m) == msgs (-) SetToBag({m})
Reply(resp, req) == msgs' = DiscardBag(req) (+) SetToBag({resp})

-----------------------------------------------------------------------------
\* Init: all nodes freshly started with empty storage (storage/helper.rs:87-...: default vote
\* (term 0, self, uncommitted)), startup() => Learner (engine_impl.rs:169-175).
Init ==
    /\ up = [n \in Server |-> TRUE]
    /\ vote = [n \in Server |-> VoteRec(0, n, FALSE)]
    /\ log = [n \in Server |-> <<>>]
    /\ committed = [n \in Server |-> NoLid]
    /\ memb = [n \in Server |-> InitMemb]
    /\ serverState = [n \in Server |-> "Learner"]
    /\ candidate = [n \in Server |-> Nil]
    /\ leader = [n \in Server |-> Nil]
    /\ accepted = [n \in Server |-> IOIdNew(VoteRec(0, n, FALSE))]
    /\ clusterCommitted = [n \in Server |-> NoCC]
    /\ msgs = EmptyBag

-----------------------------------------------------------------------------
\* do_elect (engine_impl.rs:230-254) + SaveVote self-grant notification (raft_core.rs:2155-2166)
\* + SendVote to effective voters except self (raft_core.rs:1362-1430).
\* Returns [st, msgs] for composition.
DoElect(n, st) ==
    LET newVote == VoteRec(st.vote.term + 1, n, FALSE)
        cand == [vote |-> newVote, lastLog |-> LastLid(st), cfg |-> EffCfg(st), granted |-> {}]
        r == UpdateVote(n, [st EXCEPT !.cand = cand], newVote)
        st2 == UpdateSS(n, r.st)
        reqs == {VReqMsg(n, t, newVote, LastLid(st)) : t \in Voters(EffCfg(st2)) \ {n}}
        self == VRespMsg(n, n, newVote, TRUE, NoLid, newVote)
    IN [st |-> st2, out |-> reqs \cup {self}]

\* handle_tick_election (raft_core.rs:1869-1926); election-timeout expiry abstracted.
ElectionTimeout(n) ==
    LET st == Local(n) IN
    /\ up[n]
    /\ st.ss /= "Leader"
    /\ IsVoterSt(n, st)
    /\ (Cardinality(Voters(EffCfg(st))) = 1 => st.cand = Nil)
    /\ LET r == DoElect(n, st) IN
       /\ SetLocal(n, r.st)
       /\ SendSet(r.out)
    /\ UNCHANGED up

\* ExternalCommand::Elect (raft_core.rs:1616-1623): only an is_voter guard.
TriggerElect(n) ==
    LET st == Local(n) IN
    /\ up[n]
    /\ IsVoterSt(n, st)
    /\ LET r == DoElect(n, st) IN
       /\ SetLocal(n, r.st)
       /\ SendSet(r.out)
    /\ UNCHANGED up

\* handle_initialize (raft_core.rs:827-871) -> Engine::initialize (engine_impl.rs:197-213), then elect().
Initialize(n, members) ==
    LET st == Local(n)
        c == [cfgs |-> <<members>>, nodes |-> members]
        v0 == VoteRec(0, n, TRUE)
        e == Entry(0, n, "membership", c)
        st1 == [st EXCEPT !.vote = v0, !.log = <<e>>]
        st2 == AppendMembership(n, st1, <<e>>, 0)
        r == DoElect(n, st2)
    IN
    /\ up[n]
    \* check_initialize: !is_initialized (raft_state/mod.rs:229-242)
    /\ Len(st.log) = 0 /\ st.vote.term = 0
    \* check_members_contain_me (engine_impl.rs:741-751)
    /\ n \in members
    /\ SetLocal(n, r.st)
    /\ SendSet(r.out)
    /\ UNCHANGED up

\* handle_vote_request (raft_core.rs:1483-1501) -> handle_vote_req (engine_impl.rs:273-327).
\* leaseValid: the leader-lease expiry is time-based; abstracted as a free choice.
HandleVoteRequest(n, m, leaseValid) ==
    LET st == Local(n)
        leaseApplies == st.vote.committed /\ ~m.transfer
    IN
    /\ up[n]
    /\ m.type = "VReq" /\ m.to = n
    /\ InFlight(m)
    /\ leaseValid \in BOOLEAN
    \* the lease branch is only meaningful when the local vote is committed
    /\ (~leaseApplies => ~leaseValid)
    /\ IF leaseApplies /\ leaseValid
       THEN \* engine_impl.rs:288-298: lease not expired => reject, no state change
            /\ Reply(VRespMsg(n, m.from, st.vote, FALSE, LastLid(st), m.vote), m)
            /\ UNCHANGED nodeVars
       ELSE IF ~LidGE(m.last, LastLid(st))
       THEN \* engine_impl.rs:302-316: candidate log is not up to date
            /\ Reply(VRespMsg(n, m.from, st.vote, FALSE, LastLid(st), m.vote), m)
            /\ UNCHANGED nodeVars
       ELSE \* engine_impl.rs:320-326: update_vote decides the grant
            LET r == UpdateVote(n, st, m.vote) IN
            /\ SetLocal(n, r.st)
            /\ Reply(VRespMsg(n, m.from, r.st.vote, r.ok, LastLid(r.st), m.vote), m)
            /\ UNCHANGED up

\* establish_leader (engine_impl.rs:690-716), EstablishHandler::establish (establish_handler/mod.rs:21-45)
EstablishLeader(n, st) ==
    LET cand == st.cand
        st1 == [st EXCEPT !.cand = Nil]
    IN IF st.ldr /= Nil /\ ~VoteGT(cand.vote, st.ldr.vote)
       THEN st1
       ELSE LET L == IntoLeader(cand)
                st2 == [st1 EXCEPT !.ldr = L]
                r == UpdateVote(n, st2, Committed(cand.vote))
                st4 == [r.st EXCEPT !.acc = AcceptLogIO(r.st.acc, LogIO(L.vote, L.last))]
            IN \* try_leader_handler().unwrap() (engine_impl.rs:715) requires the Leader object;
               \* it is only absent if the node is no longer in its effective membership.
               IF st4.ldr = Nil THEN st4 ELSE LeaderAppend(n, st4, "blank", EmptyCfg)

\* Notification::VoteResponse (raft_core.rs:1710-1730) -> handle_vote_resp (engine_impl.rs:330-389)
HandleVoteResponse(n, m) ==
    LET st == Local(n) IN
    /\ up[n]
    /\ m.type = "VResp" /\ m.to = n
    /\ InFlight(m)
    /\ msgs' = DiscardBag(m)
    /\ IF st.cand = Nil \/ ~LeaderIdEq(st.cand.vote, m.candVote)
       THEN UNCHANGED nodeVars  \* does_candidate_vote_match (raft_core.rs:1930-1956)
       ELSE IF m.granted /\ m.vote = st.cand.vote
       THEN LET g == st.cand.granted \cup {m.from}
                st1 == [st EXCEPT !.cand.granted = g]
            IN IF IsQuorum(st.cand.cfg, g)
               THEN SetLocal(n, EstablishLeader(n, st1))
               ELSE SetLocal(n, st1)
       ELSE \* engine_impl.rs:364-388: update to the non-committed version of resp.vote
            SetLocal(n, UpdateVote(n, st, NonCommitted(m.vote)).st)
    /\ UNCHANGED up

\* Replication stream send (replication/mod.rs:160-180, progress/entry/mod.rs:122-...):
\* the stream reads entries (prev, last] from the log store and the committed watch.
\* The sender's choice of prev is over-approximated (any index >= matching).
SendAppendEntries(l, t, prevIdx, lastIdx, commit) ==
    LET st == Local(l) L == st.ldr IN
    /\ up[l]
    /\ L /= Nil
    /\ t \in ProgNodes(L.cfg) \ {l}
    \* The stream quits once the node's accepted IO belongs to another leader id, e.g. after
    \* this node saved a newer own candidate vote (replication/mod.rs:202-212,
    \* replication/stream_state.rs:91-101: accepted_io.leader_id() != leader_vote.leader_id()).
    /\ LeaderIdEq(st.acc.vote, L.vote)
    /\ prevIdx <= lastIdx /\ lastIdx <= Len(st.log)
    /\ LidLE(commit, st.committed)
    /\ Send(AEReqMsg(l, t, L.vote, LidAt(st, prevIdx),
                     SubSeq(st.log, prevIdx + 1, lastIdx), commit, FALSE))
    /\ UNCHANGED nodeVars

\* Heartbeat worker send (core/heartbeat/worker.rs:104-115): prev = matching at broadcast
SendHeartbeat(l, t, prev, commit) ==
    LET st == Local(l) L == st.ldr IN
    /\ up[l]
    /\ L /= Nil
    /\ t \in ProgNodes(L.cfg) \ {l}
    /\ LidLE(prev, L.match[t])
    /\ (prev.idx = 0 \/ (prev.idx <= Len(st.log) /\ LidEq(LidAt(st, prev.idx), prev)))
    /\ LidLE(commit, st.committed)
    /\ Send(AEReqMsg(l, t, L.vote, prev, <<>>, commit, TRUE))
    /\ UNCHANGED nodeVars

\* handle_append_entries_request (raft_core.rs:1503-1519) -> Engine::handle_append_entries /
\* append_entries (engine_impl.rs:395-437), then update_committed with (req.vote, leader_commit).
HandleAppendEntriesRequest(n, m) ==
    LET st == Local(n)
        r == UpdateVote(n, st, m.vote)
        ccNew == CCRec(Committed(m.vote), m.commit)
    IN
    /\ up[n]
    /\ m.type = "AEReq" /\ m.to = n
    /\ InFlight(m)
    /\ IF ~r.ok
       THEN \* RejectVote -> StreamAppendError::HigherVote (errors/reject_append_entries.rs:26)
            /\ SetLocal(n, UpdateCommitted(st, ccNew))
            /\ Reply(AERespMsg(n, m.from, m.vote, m.hb, "higher", NoLid, st.vote), m)
       ELSE IF m.prev.idx /= 0 /\ ~HasLogId(r.st, m.prev)
       THEN \* ensure_log_consecutive (following_handler/mod.rs:116-141): truncate at prev, Conflict(prev)
            /\ SetLocal(n, UpdateCommitted(TruncateLogs(n, r.st, m.prev.idx), ccNew))
            /\ Reply(AERespMsg(n, m.from, m.vote, m.hb, "conflict", m.prev, NoLid), m)
       ELSE LET lastEnt == IF m.entries = <<>> THEN NoLid
                           ELSE LogId(m.entries[Len(m.entries)].term, m.entries[Len(m.entries)].node,
                                      m.prev.idx + Len(m.entries))
            IN
            /\ SetLocal(n, UpdateCommitted(FollowAppend(n, r.st, m.prev, m.entries), ccNew))
            /\ Reply(AERespMsg(n, m.from, m.vote, m.hb, "ok", LidMax(m.prev, lastEnt), NoLid), m)
    /\ UNCHANGED up

\* Leader-side handling of AppendEntries responses:
\*  ok (replication)  -> Notification::ReplicationProgress -> update_matching (raft_core.rs:1807-1813)
\*  ok (heartbeat)    -> Notification::HeartbeatProgress: leader clock only (raft_core.rs:1815-1825)
\*  conflict          -> update_conflicting: only the send window (abstracted)
\*  higher            -> Notification::HigherVote: update_vote if leader vote matches (raft_core.rs:1732-1749)
HandleAppendEntriesResponse(l, m) ==
    LET st == Local(l) IN
    /\ up[l]
    /\ m.type = "AEResp" /\ m.to = l
    /\ InFlight(m)
    /\ msgs' = DiscardBag(m)
    /\ IF m.result = "higher"
       THEN IF st.ldr /= Nil /\ st.ldr.vote = m.lvote
            THEN SetLocal(l, UpdateVote(l, st, m.hvote).st)
            ELSE UNCHANGED nodeVars
       ELSE IF m.result = "ok" /\ ~m.hb /\ st.ldr /= Nil
       THEN SetLocal(l, UpdateMatching(st, m.from, m.lid))
       ELSE UNCHANGED nodeVars
    /\ UNCHANGED up

\* Notification::LocalIO for a leader log IO (raft_core.rs:1782-1805) ->
\* update_local_progress (replication_handler/mod.rs:458-480)
HandleLocalIO(n, upto) ==
    LET st == Local(n) L == st.ldr IN
    /\ up[n]
    /\ L /= Nil
    /\ st.acc.kind = "log" /\ st.acc.vote = L.vote
    /\ upto.idx /= 0
    /\ LidLE(upto, st.acc.lid)
    /\ upto.idx <= Len(st.log) /\ LidEq(LidAt(st, upto.idx), upto)
    /\ n \in ProgNodes(L.cfg)
    /\ LidLT(L.match[n], upto)
    /\ SetLocal(n, UpdateMatching(st, n, upto))
    /\ UNCHANGED <<up, msgs>>

\* RaftMsg::ClientWrite -> write_entries (raft_core.rs:596-650): needs a Leader object
ClientWrite(n) ==
    LET st == Local(n) IN
    /\ up[n]
    /\ st.ldr /= Nil
    /\ SetLocal(n, LeaderAppend(n, st, "normal", EmptyCfg))
    /\ UNCHANGED <<up, msgs>>

\* RaftMsg::ChangeMembership -> change_membership (raft_core.rs:541-562):
\* ChangeHandler::apply requires effective == committed (change_handler.rs:39-66)
ProposeMembership(n, newCfg) ==
    LET st == Local(n) IN
    /\ up[n]
    /\ st.ldr /= Nil
    /\ st.memb.effective.lid = st.memb.committed.lid
    /\ CfgValid(newCfg)
    /\ SetLocal(n, LeaderAppend(n, st, "membership", newCfg))
    /\ UNCHANGED <<up, msgs>>

ChangeMembership(n, goal) ==
    /\ goal /= {}
    /\ ProposeMembership(n, ChangeVoters(EffCfg(Local(n)), goal, RetainRemoved))

AddLearner(n, x) ==
    LET c == EffCfg(Local(n)) IN
    /\ Len(c.cfgs) > 0
    /\ x \notin c.nodes
    /\ ProposeMembership(n, AddNodeCfg(c, x))

\* StepDownWatcher (core/step_down_watcher.rs:114-151,170-188) -> RefreshServerState ->
\* refresh_server_state (engine_impl.rs:495-508)
RefreshServerState(n) ==
    LET st == Local(n) IN
    /\ up[n]
    /\ st.ss = "Leader"
    /\ ~CfgContains(EffCfg(st), n)
    /\ st.memb.committed = st.memb.effective
    /\ SetLocal(n, UpdateInternalServerState(n, st))
    /\ UNCHANGED <<up, msgs>>

-----------------------------------------------------------------------------
\* Crash and restart

\* Crash: volatile state lost; responses addressed to the old incarnation are dropped
\* (they are delivered to the dead core's channels).
Crash(n) ==
    /\ up[n]
    /\ up' = [up EXCEPT ![n] = FALSE]
    /\ candidate' = [candidate EXCEPT ![n] = Nil]
    /\ leader' = [leader EXCEPT ![n] = Nil]
    /\ serverState' = [serverState EXCEPT ![n] = "Learner"]
    /\ memb' = [memb EXCEPT ![n] = InitMemb]
    /\ accepted' = [accepted EXCEPT ![n] = IOIdNew(vote[n])]
    /\ clusterCommitted' = [clusterCommitted EXCEPT ![n] = NoCC]
    /\ msgs' = [m \in {x \in DOMAIN msgs : ~(x.to = n /\ x.type \in {"VResp", "AEResp"})} |-> msgs[m]]
    /\ UNCHANGED <<vote, log, committed>>

\* get_membership (storage/helper.rs:329-...): last two membership entries after applied
\* (= committed after re-apply); otherwise state-machine membership (last applied membership entry).
MembFromLog(lg, c) ==
    LET mk(i) == StoredMemb(LogId(lg[i].term, lg[i].node, i), lg[i].cfg)
        after == {i \in DOMAIN lg : i > c.idx /\ lg[i].type = "membership"}
        before == {i \in DOMAIN lg : i <= c.idx /\ lg[i].type = "membership"}
        smMem == IF before = {} THEN EmptySM ELSE mk(CHOOSE i \in before : \A j \in before : j <= i)
        k2 == IF after = {} THEN 0 ELSE CHOOSE i \in after : \A j \in after : j <= i
        rest == after \ {k2}
        k1 == IF rest = {} THEN 0 ELSE CHOOSE i \in rest : \A j \in rest : j <= i
    IN IF k1 /= 0 THEN [committed |-> mk(k1), effective |-> mk(k2)]
       ELSE IF k2 /= 0 THEN [committed |-> smMem, effective |-> mk(k2)]
       ELSE [committed |-> smMem, effective |-> smMem]

\* Restart: get_initial_state (storage/helper.rs:87-...) + Engine::startup (engine_impl.rs:136-182)
StartupState(n, v, lg, c) ==
    LET st0 == [vote |-> v, log |-> lg, committed |-> c, memb |-> MembFromLog(lg, c),
                ss |-> "Learner", cand |-> Nil, ldr |-> Nil, acc |-> IOIdNew(v), cc |-> NoCC]
    IN IF IsLeader(n, st0) /\ EnableLeaderRestore
       THEN UpdateInternalServerState(n, st0)
       ELSE LET st1 == IF IsLeader(n, st0) THEN [st0 EXCEPT !.vote = NonCommitted(v)] ELSE st0
            IN [st1 EXCEPT !.ss = IF IsVoterSt(n, st1) THEN "Follower" ELSE "Learner"]

Restart(n) ==
    /\ ~up[n]
    /\ up' = [up EXCEPT ![n] = TRUE]
    /\ SetLocal(n, StartupState(n, vote[n], log[n], committed[n]))
    /\ UNCHANGED msgs

\* Network fault: message loss (RPC error / timeout)
DropMessage(m) ==
    /\ InFlight(m)
    /\ msgs' = DiscardBag(m)
    /\ UNCHANGED nodeVars

-----------------------------------------------------------------------------
\* Next (unbounded parameter domains are only used by MC wrappers / Trace).
Next ==
    \* docs/cluster_control/cluster-formation.md:26-35: initialize exactly one node, or several
    \* nodes with an identical configuration; different configurations must be avoided.
    \/ \E n \in Server : Initialize(n, Server)
    \/ \E n \in Server : ElectionTimeout(n)
    \/ \E n \in Server : TriggerElect(n)
    \/ \E n \in Server : \E m \in BagToSet(msgs) : \E b \in BOOLEAN : HandleVoteRequest(n, m, b)
    \/ \E n \in Server : \E m \in BagToSet(msgs) : HandleVoteResponse(n, m)
    \/ \E n \in Server : \E m \in BagToSet(msgs) : HandleAppendEntriesRequest(n, m)
    \/ \E n \in Server : \E m \in BagToSet(msgs) : HandleAppendEntriesResponse(n, m)
    \/ \E l, t \in Server : \E p, q \in 0..Len(log[l]) :
          /\ leader[l] /= Nil /\ leader[l].match[t].idx <= p
          /\ SendAppendEntries(l, t, p, q, committed[l])
    \/ \E l, t \in Server : SendHeartbeat(l, t, IF leader[l] = Nil THEN NoLid ELSE leader[l].match[t], committed[l])
    \/ \E n \in Server : HandleLocalIO(n, accepted[n].lid)
    \/ \E n \in Server : ClientWrite(n)
    \/ \E n \in Server : \E g \in SUBSET Server : ChangeMembership(n, g)
    \/ \E n, x \in Server : AddLearner(n, x)
    \/ \E n \in Server : RefreshServerState(n)
    \/ \E n \in Server : Crash(n)
    \/ \E n \in Server : Restart(n)
    \/ \E m \in BagToSet(msgs) : DropMessage(m)

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
\* Invariants

TypeOK ==
    /\ up \in [Server -> BOOLEAN]
    /\ \A n \in Server : vote[n].term \in Nat /\ vote[n].committed \in BOOLEAN
    /\ \A n \in Server : serverState[n] \in {"Leader", "Candidate", "Follower", "Learner"}
    /\ \A n \in Server : candidate[n] = Nil \/ candidate[n].vote.node = n
    /\ \A n \in Server : leader[n] = Nil \/ leader[n].vote.node = n

\* One established Leader object per committed leader id (meaningful in std mode;
\* in adv mode the node id is part of the leader id).
ElectionSafety ==
    \A a, b \in Server :
        (a /= b /\ leader[a] /= Nil /\ leader[b] /= Nil)
            => ~CLEq(VoteCL(leader[a].vote), VoteCL(leader[b].vote))

\* Leader object holds a committed own vote; candidate holds an uncommitted own vote.
LeaderVoteIsOwn ==
    \A n \in Server : leader[n] /= Nil => (leader[n].vote.node = n /\ leader[n].vote.committed)
CandidateVoteIsOwn ==
    \A n \in Server : candidate[n] /= Nil => (candidate[n].vote.node = n /\ ~candidate[n].vote.committed)

\* The local vote is never below the vote of a live Leader object of the same node, and a
\* live Candidate object always carries the current local vote.
VoteNotBelowLeaderOrCandidate ==
    \A n \in Server :
        /\ (leader[n] /= Nil => VoteGE(vote[n], leader[n].vote))
        /\ (candidate[n] /= Nil => vote[n] = candidate[n].vote)

\* Same log id at the same index => identical entries and identical prefixes.
LogMatching ==
    \A a, b \in Server :
        \A i \in 1..Len(log[a]) :
            (i <= Len(log[b]) /\ LidEq(LidAt(Local(a), i), LidAt(Local(b), i)))
                => \A j \in 1..i : log[a][j] = log[b][j]

\* Local committed log id is present in the local log.
CommittedEntryPresent ==
    \A n \in Server :
        committed[n].idx /= 0 =>
            /\ committed[n].idx <= Len(log[n])
            /\ LidEq(LidAt(Local(n), committed[n].idx), committed[n])

\* Committed prefixes agree across nodes (state-machine safety, observable form).
CommittedAgreement ==
    \A a, b \in Server :
        \A i \in 1..committed[a].idx :
            (i <= committed[b].idx /\ i <= Len(log[a]) /\ i <= Len(log[b])) => log[a][i] = log[b][i]

\* MembershipState validity (membership_state/mod.rs Validate) and log consistency of both
\* stored memberships for running nodes.
SMInLog(n, sm) ==
    sm.lid.idx /= 0 =>
        /\ sm.lid.idx <= Len(log[n])
        /\ LidEq(LidAt(Local(n), sm.lid.idx), sm.lid)
        /\ log[n][sm.lid.idx].type = "membership"
        /\ log[n][sm.lid.idx].cfg = sm.cfg
MembershipStateConsistent ==
    \A n \in Server : up[n] =>
        /\ LidLE(memb[n].committed.lid, memb[n].effective.lid)
        /\ SMInLog(n, memb[n].committed)
        /\ SMInLog(n, memb[n].effective)

\* Implementation precondition of Candidate::grant_by (`expect("target not in quorum set")`):
\* a matching granted response always comes from a voter of the candidate's config.
GrantedVoteResponsesFromCandidateVoters ==
    \A m \in BagToSet(msgs) :
        (/\ m.type = "VResp"
         /\ up[m.to]
         /\ candidate[m.to] /= Nil
         /\ m.granted
         /\ m.vote = candidate[m.to].vote
         /\ LeaderIdEq(candidate[m.to].vote, m.candVote))
            => m.from \in Voters(candidate[m.to].cfg)

\* An established Leader's last_log_id equals the local last log id (new indexes are assigned
\* from leader.last_log_id, proposer/leader.rs:180-...).
LeaderLastMatchesLog ==
    \A n \in Server : (up[n] /\ leader[n] /= Nil) => LidEq(leader[n].last, LastLid(Local(n)))

\* A stored Leader role is backed by a Leader object.
LeaderRoleHasLeaderObject ==
    \A n \in Server : (up[n] /\ serverState[n] = "Leader") => leader[n] /= Nil

=============================================================================
