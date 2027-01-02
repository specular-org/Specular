# Invariant evolution

Use [property-update](property-update/SKILL.md) to update the properties after a code change. It states what a finished update must account for and asks to follow every new, cleared, reordered or reused value into the code the change left alone.

Run it on a model whose behavior already matches the new version and whose [action notes](../assumption-maintenance/action-notes/) are up to date. The notes name the conditions that unchanged code relies on.

## Why this version

Each run gets the old suite, the updated behavior model and both source revisions. It is scored on obligations fixed in advance, three per update. The LLM is GPT-6.3 Astra at medium effort unless a column says otherwise.

| Guidance | 3 updates | 3 further updates | Median time per update |
|---|---:|---:|---:|
| One sentence | 8/9 | 8/9 | 258 s, 187 s |
| Acceptance criteria | 9/9 | 8/9 | 274 s, 233 s |
| Acceptance criteria + instructions on the action notes | 9/9 | 8/9 | 376 s, 349 s |
| Both earlier skills | 9/9 | not run | 362 s |

Longer guidance took more time without finding more. In the second group every version missed the same obligation, an unchanged ZooKeeper consumer that reads the first element of a queue the update can leave empty. The next comparison added one sentence for that kind of miss.

| Guidance | Astra | Terra | Hard risks verified with TLC (Astra) |
|---|---:|---:|---:|
| Acceptance criteria, action notes removed | 4/6 | 1/6 | 0/2 |
| Acceptance criteria | 5/6 | 2/6 | 0/2 |
| **Acceptance criteria + follow into unchanged consumers** | **6/6** | 2/6 | **2/2** |
| Acceptance criteria + cost to users | 5/6 | 2/6 | 0/2 |

The added sentence costs about 30 seconds per update. These are single runs on two known updates of OpenRaft and ZooKeeper, one of them the update that showed the miss. GPT-6.1 Terra did not benefit.

## Earlier skills

[property-maintenance](property-maintenance/SKILL.md) gives step-by-step rules for deciding which obligations to keep, revise, add or remove. [review-property](review-property/SKILL.md) reviews one proposed clause by contrasting two continuations from the same state.

### Compare first-pass decisions

1. Place the old specification in `old/spec/`, the source revisions in `old/source/` and `new/source/`, and their diff in `update.patch`. Set aside the scoring criteria and old decisions.
2. In [task.txt](task.txt), replace `{{SKILL}}` with the body of property-maintenance, excluding the YAML header and the later section headed `Model repairs in the two-round workflow`. For the baseline use only the material before the heading `Derive each obligation independently`. Use a fresh workspace for each decision.
3. Score each previously selected obligation independently. Require an explicit predicate or checkable condition. Count a case as complete when every selected obligation passes. Keep subsequent review separate from this score.

| Updates | Baseline | V4 |
|---|---:|---:|
| 3 etcd transitions, existing rubric | 9/12 | 8/12 |
| 8 other transitions, retrospective criteria | 8/16 | 13/16 |
| Cases passing all selected checks | 3/11 | 5/11 |

In the [paired counts](paired.json), the first bit is the baseline and the second is V4. Six checks improved and two regressed. The 17/28 to 21/28 comparison pools two rubrics and includes development cases. It measures the first decision only. The separate review skill was tried on individual drafts.

## Related implementations

- [Concrete state and transition evidence](../etcd-v0-v3/agent-runs/inv-evidence/out/report.md)
- [Judgment experiments](../etcd-v0-v3/inv-ablation/) and [requirement evidence](../etcd-v0-v3/inv-evidence-ledger/)
- [End-to-end incremental experiments](../inv-e2e/)
