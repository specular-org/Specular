# Trace Coverage

Trace validation checks the model only where real executions reach it. This reference defines how that reach is counted, how far it has to go, and how it is recorded in `harness/trace-coverage.md`. Harness Generation writes the file; Spec Validation keeps it current.

---

## What Counts

An action is **covered** when at least one trace that the current spec accepts from its first event to its last contains an event of that action, and:

1. **The action's own code ran.** The event was emitted from the code the action models, in a real execution of the system. A test may supply the inputs that lead there, but it may not stand in for the action: when a test calls a handler directly in place of the receive or dispatch loop that an action models, the handler is covered and the loop is not. An event that the trace spec or a preprocessor infers, instead of one the code emitted, covers nothing.
2. **The post-state was read from the code.** Every compared field comes from the implementation's own state at the trigger point. A constant, a value the harness predicts or derives from the model, shadow state the harness maintains itself, and a value held by a mock or a synthetic fixture are not readings. One exception: when a value cannot be read without disturbing the execution, the change that the executed operation fixes by definition (a semaphore post adds one) may be recorded in its place.
3. **A fault was really injected**, when the action models a failure. Kill or restart the process, use the system's own fail points, inject at the system-call or network layer, or make the real call fail at its real call site. A mock or stub that returns an error, and a test that edits state directly, do not count.

Real components running in one process count; a full deployment is not required. A stand-in for something outside the system (a driver, a device, an external service) is allowed and covers nothing itself.

Only complete, accepted traces count. An event in a trace that validation rejects, or in a trace whose collection was cut short, covers nothing.

## The Denominator

The denominator is every action of the model that has a code counterpart. Leave out only the actions that have none: the behavior of something outside the system (the network, a device, a peer the system does not implement), the passing of time, and bookkeeping that exists only in the model. `instrumentation-spec.md` names them; correct its list when the code shows otherwise, and say why.

An action that is hard to reach stays in the denominator.

## Unobservable Fields

A model variable or field with no counterpart in the code (history, audit, and other ghost state) is **unobservable**. Declare it, and leave it out of the post-state comparison. Declare nothing else unobservable: a field that is awkward to read is still observable.

For every covered action, compare all the observable fields the action writes. Do not drop or loosen a comparison to make a trace pass.

When every field an action writes is unobservable, its real event alone covers it. Mark it `event only`, and report the total both with and without such actions.

## Bug-Relevant Paths

Reaching an action once does not reach the branch a bug needs. For each Scenario in the modeling brief and each `MC` row of its defect ledger, drive the trigger path with a real execution, including the fault or the interleaving it depends on, and record which trace reaches it.

## Target

Cover at least 90% of the denominator.

An action may be left uncovered only with a stated reason: what was tried or what it would take, and what blocks it here (for example, no real way to lose an unsynced write, or a device this environment does not have). The amount of work is not a reason: more scenarios, more nodes, fault injection, or a slow build are part of the task.

Coverage that still falls short of 90% after that does not fail the phase. Say so on the first line of the file.

## `harness/trace-coverage.md`

```markdown
Real coverage: 63/64 (98.4%); 58/64 without event-only actions

## Actions

| Action | Status | Driven and observed by | Reason if not covered |
|--------|--------|------------------------|-----------------------|
| HandleAppendEntries | covered | Three real nodes, real RPC; state read under the node lock (`traces/replication.ndjson`) | |
| HandleTick | event only | Real timer callback; writes only `tickHistory` | |
| PowerLoss | not covered | | Tried `kill -9`: the page cache survives, so an unsynced write is never lost. Needs a block-device fault layer this environment lacks |
| DropMessage | excluded | | Behavior of the network; no code counterpart |

## Unobservable Fields

| Field | Why it has no code counterpart |
|-------|--------------------------------|
| `tickHistory` | Model-only record used by an invariant |

## Bug-Relevant Paths

| Scenario or ledger row | Trace that reaches the trigger path | Reason if none |
|------------------------|-------------------------------------|----------------|
| Scenario 2 | `traces/crash_between_term_and_vote.ndjson` | |
| D-7 | | Needs two leaders in one term, which the code never produces |
```

- **First line**: `Real coverage: <covered>/<denominator> (<percent>%)`. Append `; <n>/<denominator> without event-only actions` when there are any, and ` - below the 90% target` when it applies. Specular prints this line and shows it in the run's output index.
- **Status**: `covered`, `event only`, `not covered`, or `excluded` (outside the denominator).
- Keep the script or command that produced the counts in `harness/`, so the numbers can be recomputed whenever the traces or the spec change.

When no trace can be collected at all, write `Real coverage: 0/<denominator> (0%) - below the 90% target` and the reason.
