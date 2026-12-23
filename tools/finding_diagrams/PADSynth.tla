---- MODULE PADSynth ----
(***************************************************************************)
(* Synthesis companion to PADs.tla (evaluation sketch).  Given a state     *)
(* function Alpha (a string: the node), a set of edge labels with actions  *)
(* A(l), and a "bad" state predicate, record during one TLC run:           *)
(*   nodes  = {Alpha(s) : s reachable}, init nodes, bad nodes              *)
(*   edges  = {<<Alpha(s), l, Alpha(t)>> : s -> t reachable, A(l) holds,  *)
(*             Alpha(s) # Alpha(t)}; a step matching no label gets "?"     *)
(* and write the witnessed graph as DOT.  Cost per step: |Labels| action   *)
(* evaluations, independent of the number of nodes.                        *)
(***************************************************************************)
LOCAL INSTANCE TLC
LOCAL INSTANCE Sequences
LOCAL INSTANCE TLCExt
LOCAL INSTANCE IOUtils
LOCAL INSTANCE FiniteSets
LOCAL INSTANCE FiniteSetsExt

LOCAL K(kind, name) == "s:pads_" \o kind \o "_" \o name
LOCAL Record(key, S) ==
    LET old == TLCGetOrDefault(key, {})
    IN S \subseteq old \/ TLCSet(key, TLCEval(old \cup S))
LOCAL Merged(key) ==
    LET all == TLCGet("all:named")
    IN IF key \in DOMAIN all THEN UNION {all[key][w] : w \in DOMAIN all[key]} ELSE {}

\* CONSTRAINT conjunct.
SynthNodes(name, Alpha, Bad) ==
    /\ TLCGet("level") = 1 =>
         /\ TLCSet(K("e", name), TLCGetOrDefault(K("e", name), {}))
         /\ TLCSet(K("b", name), TLCGetOrDefault(K("b", name), {}))
         /\ Record(K("i", name), {Alpha})
    /\ Record(K("n", name), {Alpha})
    /\ Bad => Record(K("b", name), {Alpha})

\* Use exactly the same labels in the graph and in the counterexample.
LOCAL MatchedLabels(Labels, A(_)) ==
    LET ls == {l \in Labels : A(l)}
    IN IF ls = {} THEN {"?"} ELSE ls

\* ACTION_CONSTRAINT conjunct.  A step is recorded iff it changes V (V should
\* include Alpha).  If V changes but Alpha does not, the step is a self-loop on
\* its node: use this to draw repetition (e.g. V = <<Alpha, counter>> shows a
\* counter that keeps moving inside one node as a loop).
SynthEdgesV(name, Alpha, V, Labels, A(_)) ==
    V' = V \/
    Record(K("e", name), {<<Alpha, l, Alpha'>> : l \in MatchedLabels(Labels, A)})

\* Same with V = Alpha: only steps between different nodes, no self-loops.
SynthEdges(name, Alpha, Labels, A(_)) == SynthEdgesV(name, Alpha, Alpha, Labels, A)

\* In the trace cfg use ALIAS PD_Alias with PD_Alias == SynthAlias(Alpha, Labels, AL).
\* The labels belong to the step OUT of the printed state, including a lasso's
\* closing step. For SynthEdgesV, use SynthAliasV with the same V.
SynthAliasV(Alpha, V, Labels, A(_)) ==
    [alpha |-> Alpha, dest |-> Alpha',
     edgeLabels |-> IF V' = V THEN {} ELSE MatchedLabels(Labels, A)]

SynthAlias(Alpha, Labels, A(_)) == SynthAliasV(Alpha, Alpha, Labels, A)

SynthEdgeSet(name) == Merged(K("e", name))

LOCAL Q(s) == "\"" \o s \o "\""
LOCAL Join(S) == FoldSet(LAMBDA s, acc : acc \o s, "", S)

SynthDot(name) ==
    LET N == Merged(K("n", name))  I == Merged(K("i", name))  B == Merged(K("b", name))
        E == Merged(K("e", name))
        Node(n) == Q(n) \o " [shape=box"
                   \o (IF n \in I THEN ", peripheries=2" ELSE "")
                   \o (IF n \in B THEN ", color=red, fontcolor=red, penwidth=2" ELSE "") \o "];\n"
        Edge(e) == Q(e[1]) \o " -> " \o Q(e[3]) \o " [label=" \o Q(e[2])
                   \o (IF e[3] \in B /\ e[1] \notin B THEN ", color=red, fontcolor=red, penwidth=2" ELSE "")
                   \o (IF e[2] = "?" THEN ", style=dotted" ELSE "") \o "];\n"
    IN "digraph " \o Q(name) \o " {\nlabelloc=t; label=" \o Q(name) \o ";\n"
         \o Join({Node(n) : n \in N}) \o Join({Edge(e) : e \in E}) \o "}\n"

\* POSTCONDITION conjunct.
SynthWrite(name) ==
    LET r == Serialize(SynthDot(name), name \o ".dot",
                 [format |-> "TXT", charset |-> "UTF-8",
                  openOptions |-> <<"WRITE", "CREATE", "TRUNCATE_EXISTING">>])
    IN /\ r.exitValue = 0 \/ (PrintT(r.stderr) /\ FALSE)
       /\ PrintT([pad |-> name,
                  exhaustive |-> TLCGet("config").mode = "bfs" /\ TLCGet("stats").queue = 0,
                  nodes |-> Cardinality(Merged(K("n", name))),
                  edges |-> Cardinality(Merged(K("e", name))),
                  badNodes |-> Cardinality(Merged(K("b", name))),
                  unlabeled |-> Cardinality({e \in Merged(K("e", name)) : e[2] = "?"})])
====
