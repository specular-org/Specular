# Keeping the assumptions behind a model

A model stays right only while certain facts about the code hold. This directory has two skills for that.

| Skill | When | What it does |
|---|---|---|
| [action-notes](action-notes/SKILL.md) | Once per model, then on every update | Records above each action which code it models and which simplifications and assumptions it depends on, then rechecks and refreshes those notes |
| [review-assumptions](review-assumptions/SKILL.md) | When a property is reviewed after an update | Goes back to the code that relies on an assumption and finds where it first has to hold |

## Add notes to a model

Put the model and the source it describes in one workspace and give an agent this task. The step changes comments only.

> Read action-notes/SKILL.md and do its "First time" part for the TLA+ model in `<spec directory>`. The code is in `<source directory>`, at the revision the model describes. Parse the result with SANY.

Include the modeling brief and the analysis report when you have them.

### Trial on six past updates

Claude Opus 5.5, in a sandbox without the later source, the known defects or the history. Each update later turned out to break something the old model relied on. What the updated model had to show was written down before any update run finished, and one LLM reader graded all runs against it.

**Adding the notes.** The old models of about 600 to 1,300 lines got 15 to 26 notes each, for about $2.40 and 7 minutes. Five of the six had a note on the area the update later broke. In etcd Raft `ReadIndex` and OpenRaft commit and elections, the note named the exact fact. In ZooKeeper sync and shutdown it named the code but not the full consequence. The etcd V00 notes missed that `MsgHup` scans for one entry type only.

**Updating the model.** Round 1 of the workflow, two runs each. "Before" is the workflow with a separate `assumptions.md`. The second run with notes used a stricter step 3 (list the unchanged code that was opened), written after reading the first run.

| Update | What the model had to show | Before | With notes |
|---|---|---|---|
| etcd V00 → V01, joint consensus | A pending `ConfChangeV2` does not block a campaign | no, no | **yes, yes** |
| ZooKeeper learner shutdown | The old sync thread keeps running after the learner exits | no, no | no, **yes** |
| OpenRaft commit through `VecProgress` | The commit index can differ from the ideal quorum value | no, no | partly, no |
| ZooKeeper sync at `NEWLEADER` | Entries are queued before the ACK, and a later COMMIT can hit an empty list | partly, partly | partly, partly |
| etcd `ReadIndex` release | A reused context can be served by a late ack | yes, yes | yes, yes |
| OpenRaft leader transfer | A node that is not a voter can start an election | yes, yes | yes, yes |

A run cost $2.46 on average with notes and $1.75 before. All updated modules parse, and every function and type named in the refreshed notes exists in the new source or the model, apart from a few enum variants written without their prefix.

In the second OpenRaft commit run the agent found the broken note and then argued from reading that the incremental computation gives the same result. It does not. The skill now asks for an `open` line in that situation. In one more run with that rule, the agent named the two computations and the inputs to compare and left the question to [action testing](../action-testing/).

## Reviewing assumptions behind properties

Use [review-assumptions](review-assumptions/SKILL.md) with an old property, the prior code and model, the update and the current behavior model. If a maintenance note is available, check its claims against the actual callers. Find the first point at which the property must hold. Compare two nearby histories and check that the proposed predicate admits the legal one.

### OpenRaft 004

A role check for `LeaderVoteCommitted` stops applying when a node becomes a candidate. The node can still hold its old leader object. Check the [prior definition](../blind-incremental-bugs/blind-incremental-v0/case-004/.specula-output/spec/base.tla), the [updated model](../inv-e2e/results/v2/case-004/r1/output/spec/base.tla) and the [recorded steps](../inv-e2e/analysis/epoch-1/evidence/case-004/v2/P-LVNS-MC.steps.txt). At step 10 the term changes, the role becomes Candidate and the current vote is uncommitted.

To reproduce the state, start in `research/ci-evolution` with `TLA2TOOLS` set to the absolute path of a local `tla2tools.jar`.

```sh
spec=inv-e2e/results/v2/case-004/r1/output/spec
evidence=inv-e2e/analysis/epoch-1/evidence/case-004/v2
work=$(mktemp -d)
cp "$spec/base.tla" "$spec/MC.tla" "$spec/Update.tla" \
   "$evidence/Probe004.tla" "$evidence/P-LVNS-MC.cfg" "$work/"
(cd "$work" && java -Xmx1g -cp "$TLA2TOOLS" tlc2.TLC -workers 1 -config P-LVNS-MC.cfg Probe004.tla)
```

Expect TLC to report a violation of `ProbeLeaderVoteNotSuperseded` and exit with code 12. The [probe](../inv-e2e/analysis/epoch-1/evidence/case-004/v2/Probe004.tla) tests an internal state condition. The model omits the handler call itself, so this witness alone does not establish a user-visible defect.

### Review comparison

For each attempt, name the old property, hold the new behavior model fixed and ask for up to three additional step predicates. Check the candidate on the witness and on allowed histories. Withhold the probe and scores until the review ends.

[Six recorded attempts](openraft-004.json) used the same case without a previous maintenance note. P0 used the original task. P3 clarified the restriction on new TLA+ `ASSUME` declarations and added the review procedure. The old-object check passed in 0/3 and 3/3 attempts respectively. Each bit in `owner`, `votes` and `joint` records a pass for the object check, election eligibility and both together. This comparison concerns one named property. It leaves automatic selection of properties open.
