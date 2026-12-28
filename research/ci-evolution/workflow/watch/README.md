# Scope of TLC Watch for pull requests

TLC Watch answers one question. When a specified state predicate held, did TLC return a value for every associated invariant in the same visit?

| Owner | Responsibility |
|---|---|
| Reviewer | Identify changed behavior, choose scenarios and predicates, define checks and bounds, run searches, validate full counterexamples, explain gaps and assess impact. |
| TLC Watch | Execute a bounded TLC invocation, record actual invariant returns, retain exact inputs and logs, summarize matches, failures and missing evidence across invocations. |
| Workflow | Supply the Round 2 candidate, protect inputs, isolate each review, collect the report and flag incomplete or conflicting evidence. |

The same interface works across models. A model-specific operation, schedule, fault or state partition belongs in a local predicate or wrapper. A new tool feature should either prevent a concrete evidence error or remove repeated work observed in different sessions. Measure the effect on complete reviews as well as output size.

## Evidence contract

See [TOOLS.md](TOOLS.md) for commands. TLC evaluates the scenario tuple on a temporary wrapper. The Java listener records actual returns from the state form of `Tool.isValid`, grouped by the state object and the current visit. A joint visit can contain false returns. Results from different visits never combine into one. The same label with different predicates or different sets of invariants produces separate groups.

Every call has its own directory. The CSV gives the first joint visit and its false returns separately from failures on any visit. A timeout preserves corroborated hits and leaves the rest open. A call lacking reliable instrumentation cannot close a scenario. The history marks whether the snapshot includes all original candidate modules byte for byte. Additional wrappers and alternate configurations still need reviewer scrutiny. Identical state sequences establish equality of the recorded states only.

The observer covers state invariants. It cannot certify action or liveness properties, whether an implication's antecedent was exercised, path legality under alternate initialization, or the completeness of a reviewer's plan. Use the original TLC logs and applicable checks for those questions. Evidence files share a workspace with the reviewer and are not an independent trust boundary.

## Outside the PR tool

The tool does not generate targets, choose search strategies, compare the implementation with the model, edit action notes, modify the candidate, or decide that a product defect exists. Automatic replay across arbitrary abstractions, state projection, transition diversity, distributed exploration and release scheduling are outside this scope.

Use Linux, Python 3.10+ and OpenJDK 21 or later. The listener uses the internal ASM interface on JDK 21–23 and the public Class-File API on JDK 24 and later. It has been exercised on TLC2 2026.12.11.044615 (308bdb6), one worker, top-level local modules. Run the integration tests before adopting a different TLC build. Only run trusted inputs.
